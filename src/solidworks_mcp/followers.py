"""Path mates whose component turns with the path: a second corner of it rides on a curve that runs one length ahead along
the tangents, or on the path itself."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import geometry as g
from . import shapes
from . import tools_assembly as ta
from .com import SW, to_mm
from .errors import SwError

Vec = list[float]

_STEP = 0.0005  # m between the points a curve is fitted through
_MOST = 3000  # points of a fitted curve; longer paths take longer steps
_CORNER = 0.5  # deg: a path that turns more than this at a joint has a corner there
_TURNED = 0.05  # deg the follower may stand off the tangent
_OFF = 1e-6  # m the corner may be beside the path, besides how well its curve is fitted


def dot(a: Vec, b: Vec) -> float:
    return sum(x * y for x, y in zip(a, b))


def cross(a: Vec, b: Vec) -> Vec:
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def unit(v: Vec) -> Vec:
    n = math.hypot(*v)
    return [c / n for c in v]


def between(a: Vec, b: Vec) -> float:
    """Angle between two directions, 0 to 180 deg."""
    return math.degrees(math.atan2(math.hypot(*cross(a, b)), dot(a, b)))


def ahead(p: Vec, way: Vec, length: float) -> Vec:
    return [a + length * b for a, b in zip(p, way)]


# ---------------------------------------------------------------------------------------------------- the path


class Piece:
    """One curve of the path. `out` takes points of its own coordinates (a sketch's, a component's) to the assembly, `back`
    the other way. SolidWorks lets go of a curve together with its edge, so that is held on to."""

    def __init__(self, curve: Any, points: list[Vec], out: Callable[[Vec], Vec], back: Callable[[Vec], Vec], edge: Any = None):
        self.curve, self.points, self.out, self.back, self.edge = curve, points, out, back, edge

    def way(self, d: Vec) -> Vec:
        o = self.out([0.0, 0.0, 0.0])
        return unit([a - b for a, b in zip(self.out(d), o)])

    def on(self, own: Vec) -> tuple[Vec, Vec]:
        """The point of the curve nearest to one in its own coordinates, and the direction it runs there, in the assembly."""
        q = list(self.curve.GetClosestPointOn(*own))
        d = list(self.curve.Evaluate2(q[3], 1))[3:6]
        if math.hypot(*d) < 1e-12:
            raise SwError("The path has a point without a direction (two spline points on top of each other?).")
        return self.out(q[:3]), self.way(d)


@dataclass
class Sample:
    piece: int
    at: Vec
    way: Vec


def closer(points: list[Vec], step: float) -> list[Vec]:
    """More points along a polyline, no farther apart than a step."""
    out = [points[0]]
    for a, b in zip(points, points[1:]):
        n = max(1, math.ceil(math.dist(a, b) / step - 1e-9))
        out += [[p + (q - p) * k / n for p, q in zip(a, b)] for k in range(1, n + 1)]
    return out


class Track:
    """The path as points with their tangents, one sense all along, in the assembly (m)."""

    def __init__(self, pieces: list[Piece]):
        self.pieces = pieces
        ends = [(tuple(p.out(p.points[0])), tuple(p.out(p.points[-1]))) for p in pieces]
        order = shapes.order_chain(ends, tol=1e-7) if len(pieces) > 1 else [(0, False)]
        self.length = sum(math.dist(a, b) for p in pieces for a, b in zip(p.points, p.points[1:]))
        self.step = max(_STEP, self.length / _MOST)
        self.samples: list[Sample] = []
        self.joints: list[tuple[int, float]] = []  # the sample at each joint of two pieces, and how far the path turns there
        for i, turned in order:
            along = closer(pieces[i].points, self.step)
            run = [Sample(i, *pieces[i].on(p)) for p in (along[::-1] if turned else along)]
            for k, s in enumerate(run):  # the curve may run the other way
                a, b = run[max(0, k - 1)].at, run[min(len(run) - 1, k + 1)].at
                if dot(s.way, [q - p for p, q in zip(a, b)]) < 0:
                    s.way = [-c for c in s.way]
            if self.samples:
                self.joints.append((len(self.samples) - 1, between(self.samples[-1].way, run[0].way)))
                run = run[1:]
            self.samples += run
        self.closed = math.dist(self.samples[0].at, self.samples[-1].at) < 1e-7
        if self.closed:
            self.joints.append((0, between(self.samples[-1].way, self.samples[0].way)))

    def nearest(self, p: Vec) -> int:
        return min(range(len(self.samples)), key=lambda i: math.dist(self.samples[i].at, p))

    def at(self, p: Vec) -> tuple[Vec, Vec]:
        """The point of the path nearest to p and its tangent there, exactly."""
        i, n = self.nearest(p), len(self.samples)
        s = self.samples[i]
        for j, _ in self.joints:  # beside one the nearest sample may lie on the other curve, and that goes on beyond its end
            if min(abs(i - j), n - 1 - abs(i - j) if self.closed else n) <= 1:
                before, after = self.samples[j - 1], self.samples[j + 1]
                s = after if dot([u - v for u, v in zip(p, self.samples[j].at)], [u + v for u, v in zip(before.way, after.way)]) >= 0 else before
        piece = self.pieces[s.piece]
        q, way = piece.on(piece.back(p))
        return q, way if dot(way, s.way) >= 0 else [-c for c in way]

    def behind(self, p: Vec, q: Vec, sense: int) -> bool:
        """Whether q lies the other way along the path from p than `sense` says."""
        n, far = len(self.samples), sense * (self.nearest(q) - self.nearest(p))
        return ((far + n // 2) % n - n // 2 if self.closed else far) < 0

    def check_corners(self) -> None:
        for i, turn in self.joints:
            if turn > _CORNER:
                raise SwError(f"The path has a corner of {turn:.1f} deg at {[round(to_mm(c), 3) + 0.0 for c in self.samples[i].at]} mm, and there is no tangent to follow through it. "
                              "Round it (an arc between the lines), or use path_orientation='two_point', which passes corners like a carriage on two rollers.")

    def spot(self, i: int, sense: int, length: float) -> tuple[int, Vec]:
        """The point one length (as the crow flies) from sample i along the path, and the sample to start from: an earlier one
        where the path ends too soon."""
        n = len(self.samples)
        if not self.closed:
            end = self.samples[-1 if sense > 0 else 0].at
            fits = [k for k in range(n) if math.dist(self.samples[k].at, end) >= length]
            if not fits:
                raise SwError(f"The path is shorter than the {to_mm(length):g} mm between the two corners of the follower.")
            i = min(i, max(fits)) if sense > 0 else max(i, min(fits))
        p, before = self.samples[i].at, self.samples[i].at
        for k in range(1, n):
            q = self.samples[(i + sense * k) % n].at
            if (far := math.dist(p, q)) >= length:
                near = math.dist(p, before)
                t = (length - near) / (far - near) if far > near else 1.0
                return i, [a + (b - a) * t for a, b in zip(before, q)]
            before = q
        raise SwError(f"The path is nowhere {to_mm(length):g} mm across, the distance between the two corners of the follower.")


def _tessellated(curve: Any, start: Vec, end: Vec) -> list[Vec]:
    tp = list(curve.GetTessPts(1e-5, _STEP, ta._doubles(start), ta._doubles(end)) or [])
    points = [tp[i:i + 3] for i in range(0, len(tp) - 2, 3)]
    if math.dist(start, end) > 1e-7:
        return points or [start, end]
    if len(points) < 3:
        raise SwError("SolidWorks gives no points along this closed path. Split it into two curves (two arcs of the circle).")
    return points


def path_pieces(doc: Any, path: str) -> tuple[list[Piece], list[Any], str | None]:
    """The curves of a path (a sketch or an edge), its sketch segments (none for an edge) and the component it belongs to."""
    from .tools_sketch import SketchFrame

    same: Callable[[Vec], Vec] = lambda p: list(p)[:3]  # noqa: E731
    if path.startswith("edge"):
        ref = g.resolve(doc, path)
        owner = g.component_of(path)
        at = g.Placement(g.find_component(doc, owner)) if owner else None
        prm = SW.cast(ref.obj.GetCurveParams3(), "ICurveParamData")
        curve = SW.cast(ref.obj.GetCurve(), "ICurve")
        return [Piece(curve, _tessellated(curve, *g.edge_ends(ref.obj, prm)), at.point if at else same, at.local if at else same, ref.obj)], [], owner
    sketch, segs, owner = ta._path_segments(doc, path)
    at = g.Placement(g.find_component(doc, owner)) if owner else None
    frame = None if sketch.Is3D() else SketchFrame(sketch)

    def out(p: Vec) -> Vec:
        p = frame.to_model(list(p)) if frame else list(p)
        return at.point(p) if at else p

    def back(p: Vec) -> Vec:
        p = at.local(p) if at else list(p)
        return frame.to_sketch(p) if frame else p

    return [Piece(SW.cast(s.GetCurve(), "ICurve"), ta._segment_points(s), out, back) for s in segs], segs, owner


# ---------------------------------------------------------------------------------------------------- the follower


def turned_to(forward: Vec, ahead_way: Vec, own_up: Vec, up_way: Vec) -> list[Vec]:
    """Orientation (rows are the turned axes) that takes a component's own direction `forward` to `ahead_way`, and its own
    `own_up` as near as that leaves it to `up_way`."""
    side = unit(cross(forward, own_up))
    top = unit(cross(side, forward))
    side_way = unit(cross(ahead_way, up_way))
    top_way = unit(cross(side_way, ahead_way))
    return [[forward[i] * ahead_way[k] + top[i] * top_way[k] + side[i] * side_way[k] for k in range(3)] for i in range(3)]


def _faces_along(comp: Any, forward: Vec) -> list[tuple[Any, Vec]]:
    """Flat faces of a component that lie along a direction (its own coordinates) and its three planes, with their normals."""
    out = []
    for b in SW.cast_all(comp.GetBodies2(0), "IBody2"):
        for f in SW.cast_all(b.GetFaces(), "IFace2"):
            if SW.cast(f.GetSurface(), "ISurface").IsPlane():
                out.append((g.Ref(f, "face", "face"), list(f.Normal)[:3]))
    out += [(f"plane:{comp.Name2}/{name}", n) for name, n in (("Right", [1.0, 0.0, 0.0]), ("Top", [0.0, 1.0, 0.0]), ("Front", [0.0, 0.0, 1.0]))]
    return [(what, n) for what, n in out if abs(dot(n, forward)) < 1.7e-4]  # sine of 0.01 deg


def _up_plane(doc: Any, up: str) -> Vec:
    """The normal of the plane that says which way is up."""
    ref = g.resolve(doc, up)
    flat = ref.obj.GetTypeName2() == "RefPlane" if ref.kind == "feature" else ref.kind == "face" and SW.cast(ref.obj.GetSurface(), "ISurface").IsPlane()
    if not flat:
        raise SwError(f"up={up}: give a plane or a flat face whose normal points up, e.g. 'plane:Top'.")
    from .tools_motion import _line_of

    return _line_of(doc, up)[1]


def _mated(doc: Any, asm: Any, kind: int, made: list[str], *picks: Any) -> str:
    """A mate of two entities: references, Refs, or functions that select something with mark 1."""
    C = SW.C
    doc.ClearSelection2(True)
    for p in picks:
        if isinstance(p, str):
            g.select(doc, p, mark=1)
        elif isinstance(p, g.Ref):
            p.select(doc, mark=1)
        else:
            p()
    res = asm.AddMate5(kind, C.swMateAlignCLOSEST, False, 0, 0, 0, 0.001, 0.001, 0, 0, 0, False, False, 0, 0)
    mate, err = res if isinstance(res, tuple) else (res, 0)
    doc.ClearSelection2(True)
    if mate is None:
        raise SwError(f"SolidWorks could not tie the follower to the path ({ta.const_name('swAddMateError_', err)}).")
    made.append(ta._last_mate(doc))
    return made[-1]


def _marked(doc: Any, seg: Any, sketch: str, at: Vec) -> Callable[[], None]:
    """Selects a curve of a sketch at a point (m). Where the curve has several places for a corner, the solver goes by that point
    and not by where the corner is, and only a selection by name keeps it: Select4 leaves out the point of its ISelectData, and
    SetSelectionPoint2 changes nothing."""
    def pick() -> None:
        sel = SW.cast(doc.SelectionManager, "ISelectionMgr")
        if doc.Extension.SelectByID2(f"{seg.GetName()}@{sketch}", "EXTSKETCHSEGMENT", *at, True, 1, None, 0):
            n = sel.GetSelectedObjectCount2(-1)
            if SW.app.IsSame(sel.GetSelectedObject6(n, -1), seg) == 1:
                return
            sel.DeSelect2(n, -1)
        data = SW.cast(sel.CreateSelectData(), "ISelectData")
        data.Mark = 1
        seg.Select4(True, data)

    return pick


def ahead_curve(track: Track, sense: int, length: float) -> list[Vec]:
    """Where the second corner of a follower goes that stands along the tangent everywhere."""
    return [ahead(s.at, s.way, sense * length) for s in track.samples]


def fitted(track: Track, sense: int, length: float, distance: Callable[[Vec], float]) -> float:
    """Largest distance of the fitted curve from where it should be, between the points it was fitted through: at 200 places
    along the path and at every joint, where it has a kink."""
    n = len(track.samples)
    spots = {round(k * (n - 2) / 199) for k in range(200)} | {k for i, _ in track.joints for k in (i - 1, i) if 0 <= k < n - 1}
    worst = 0.0
    for k in spots:
        a, b = track.samples[k], track.samples[k + 1]
        p, way = track.at([(u + v) / 2 for u, v in zip(a.at, b.at)])
        worst = max(worst, distance(ahead(p, way, sense * length)))
    return worst


def _carrier(doc: Any, owner: str) -> Any:
    """What has to stand still for a path on a component: the sub-assembly for what is inside it, unless that is flexible."""
    comp = g.find_component(doc, owner)
    top = g.find_component(doc, comp.Name2.split("/")[0])
    return comp if top.Solving == SW.C.swComponentFlexibleSolving else top


def _held(doc: Any, comp: Any, made: list[str], carrier: Any) -> list[str]:
    """What is to be said of mates that hold the follower, and of those that may let the component move whose path its curves
    were made from (`carrier`)."""
    limits, out = ta._within_limits(doc), []
    if ways := limits.get(comp.Name2):
        out.append(f"{comp.Name2} goes along the path only as far as {', '.join(ways)} lets it, and not at all where another mate holds it too.")
    elif comp.GetConstrainedStatus() == SW.C.swFullyConstrained:
        out.append(f"{comp.Name2} cannot move along the path: its other mates hold it ({', '.join(n for n in ta._held_by(doc, comp.Name2) if n not in made)}).")
    if carrier is not None and (ways := limits.get(name := carrier.Name2)):
        out.append(f"The path belongs to {name}, which {', '.join(ways)} may let move, and the curves made for the follower would stay behind: fix {name} (edit_component action='fix'), or draw the path in the assembly.")
    return out


def follow(doc: Any, asm: Any, refs: list[str], orientation: str, forward: str | None, up: str | None, reverse: bool, made: list[str]) -> dict[str, Any]:
    """The mates of path_orientation 'tangent' and 'two_point'. What is created is added to `made`."""
    C = SW.C
    if not forward:
        raise SwError(f"path_orientation='{orientation}' needs forward='vertex@Comp-1/x,y,z': a second corner of the same component, ahead of the first.")
    if doc.IsExploded():
        raise SwError("The assembly is shown exploded: collapse it first with exploded_view(show=False).")
    comp, first = ta._corner(doc, refs[0], "refs[0]")
    other, second = ta._corner(doc, forward, "forward")
    if other.Name2 != comp.Name2:
        raise SwError(f"forward is a corner of {other.Name2}; it has to be on {comp.Name2}, the component that follows the path.")
    if comp.IsFixed():
        raise SwError(f"{comp.Name2} is fixed and cannot follow a path: edit_component(components=['{comp.Name2}'], action='float') lets it go.")
    a, b = list(first.GetPoint())[:3], list(second.GetPoint())[:3]
    length = math.dist(a, b)
    if length < 1e-4:
        raise SwError("forward is the same corner as refs[0]; give another one, some way ahead of it.")
    own = unit([q - p for p, q in zip(a, b)])
    up_way = _up_plane(doc, up) if up else None
    path = refs[1].strip()
    pieces, segs, owner = path_pieces(doc, path)
    carrier = _carrier(doc, owner) if owner else None
    if carrier is not None and not carrier.IsFixed() and carrier.GetConstrainedStatus() != C.swFullyConstrained:
        raise SwError(f"{path} belongs to {carrier.Name2}, which can move, and the curve that turns the follower would stay behind. Fix {carrier.Name2} first (edit_component action='fix'), or draw the path in the assembly.")
    track = Track(pieces)
    tangent = orientation == "tangent"
    if tangent:
        track.check_corners()

    rows, origin = ta._pose(comp)
    place = g.Placement(comp)
    now = place.direction(own)
    i = track.nearest(place.point(a))
    sense = (1 if dot(now, track.samples[i].way) >= 0 else -1) * (-1 if reverse else 1)
    if tangent:
        p, way = track.samples[i].at, [sense * c for c in track.samples[i].way]
        q = ahead(p, way, length)
    else:
        i, q = track.spot(i, sense, length)
        p = track.samples[i].at
        way = unit([v - u for u, v in zip(p, q)])

    lateral = None
    if up_way:
        along = _faces_along(comp, own)
        if not along:
            raise SwError(f"{comp.Name2} has no flat face or plane of its own along the line from refs[0] to forward, which up needs to hold it upright. Choose two corners along an edge, or leave up out.")
        lateral = min(along, key=lambda t: abs(dot(place.direction(t[1]), up_way)))  # what stands most upright now is its side
        own_up = unit(cross(lateral[1], own))
        if dot(place.direction(own_up), up_way) < 0:
            own_up = [-c for c in own_up]
        steep = min(min(v, 180 - v) for v in (between(s.way, up_way) for s in track.samples))
        if min(between(way, up_way), 180 - between(way, up_way)) < 1e-3:
            raise SwError(f"The path runs along the normal of {up} where the follower starts, so {up} cannot say which way is up. Give another plane.")
    else:  # as it stands now, as far as the path leaves it
        axes = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
        own_up = max(axes, key=lambda v: math.hypot(*cross(v, own)) * math.hypot(*cross(place.direction(v), way)))
    turned = turned_to(own, way, own_up, up_way or place.direction(own_up))
    # the solver starts on the solution that is meant: from elsewhere it can turn the follower round
    meant = [p[k] - sum(a[j] * turned[j][k] for j in range(3)) for k in range(3)]
    ta._placed_at(comp, turned, meant)

    out: dict[str, Any] = {"mate": None, "type": "path", "path_orientation": orientation, "mates": [], "curves": []}
    fit = ahead_fit = 0.0
    if len(segs) > 1:  # one curve closely through the chain, as for the other path mates
        curve, on = ta._spline_through(doc, [s.at for s in track.samples], made)
        out["curves"].append(on)
        chain = SW.cast(curve.GetCurve(), "ICurve")
        fit = fitted(track, sense, 0.0, lambda p: math.dist(p, list(chain.GetClosestPointOn(*p))[:3]))
    elif segs:
        curve, on = segs[0], g.resolve(doc, path).obj.Name + (f"@{g.find_component(doc, owner).GetSelectByIDString()}" if owner else "")
    path_at: Callable[[Vec], Any] = (lambda at: _marked(doc, curve, on, at)) if segs else lambda at: path
    if tangent:
        front, name = ta._spline_through(doc, ahead_curve(track, sense, length), made)
        out["curves"].append(name)
        line = SW.cast(front.GetCurve(), "ICurve")
        ahead_fit = fitted(track, sense, length, lambda p: math.dist(p, list(line.GetClosestPointOn(*p))[:3]))
    ahead_at = _marked(doc, front, name, q) if tangent else path_at(q)
    corners = [g.Ref(v, "vertex", what) for v, what in ((first, refs[0]), (second, forward))]
    out["mates"] = [_mated(doc, asm, C.swMateCOINCIDENT, made, corners[0], path_at(p)), _mated(doc, asm, C.swMateCOINCIDENT, made, corners[1], ahead_at)]
    if lateral:
        out["mates"].append(_mated(doc, asm, C.swMatePERPENDICULAR, made, lateral[0], up))
    out["mate"] = out["mates"][0]
    for name in out["curves"]:
        doc.ClearSelection2(True)
        if (f := g.feature_by_name(doc, name)) is not None and f.Select2(False, 0):
            doc.BlankSketch()
    doc.ClearSelection2(True)
    SW.rebuild(doc)

    # what came of it, measured on the source curves
    for again in (True, False):
        place = g.Placement(comp)
        v1, v2 = place.point(a), place.point(b)
        if tangent or not track.behind(v1, v2, sense):
            break
        if not again:
            raise SwError("SolidWorks turned the follower round: its forward corner is on the path behind refs[0]. Nothing was kept. Move it about as it is to stand (edit_component) and try again.")
        ta._placed_at(comp, turned, meant)  # both corners fit the path that way as well
        SW.rebuild(doc)
    q, t = track.at(v1)
    beside, turn = math.dist(v1, q), between([y - x for x, y in zip(v1, v2)], [sense * c for c in t])
    if beside > fit + _OFF or (tangent and turn > _TURNED):
        raise SwError(f"SolidWorks solved the mates another way: the corner is {to_mm(beside):.4f} mm beside the path and the follower {turn:.3f} deg off its direction. "
                      "Nothing was kept. Move it near the path, about as it is to stand (edit_component), suppress the other mates that hold it, and try again.")
    out |= {"forward_length_mm": round(to_mm(length), 4), "vertex_at_mm": [round(to_mm(c), 4) + 0.0 for c in v1], "off_path_mm": round(to_mm(beside), 5)}
    if fit or ahead_fit:
        out["fit_deviation_mm"] = round(to_mm(max(fit, ahead_fit)), 5)
    warnings, notes = [], []
    if tangent:
        out["tangent_error_deg"] = round(max(turn, math.degrees(math.atan2(ahead_fit, length))), 4)
    else:
        far, _ = track.at(v2)
        if (off := math.dist(v2, far)) > fit + _OFF:
            raise SwError(f"SolidWorks left the forward corner {to_mm(off):.4f} mm beside the path. Nothing was kept.")
        middle = [(x + y) / 2 for x, y in zip(v1, v2)]
        out |= {"angle_to_tangent_deg": round(turn, 4), "mid_offset_mm": round(to_mm(math.dist(middle, track.at(middle)[0])), 4)}
        notes.append("angle_to_tangent_deg and mid_offset_mm hold where it stands now: a carriage on two points cuts the corner, the more the tighter the path bends.")
    if up_way:
        tilt = abs(90 - between(place.direction(lateral[1]), up_way))
        if tilt > _TURNED:
            raise SwError(f"SolidWorks left the follower leaning by {tilt:.3f} deg against {up}. Nothing was kept.")
        if steep < 5:
            warnings.append(f"The path comes within {steep:.1f} deg of the normal of {up}, where that plane cannot hold the follower upright.")
    out["roll"] = "held" if up_way else "free"
    if not up_way:
        notes.append("It can still roll about its forward direction; up='plane:Top' (a plane whose normal is up) holds it.")
    warnings += _held(doc, comp, made, carrier if out["curves"] else None)
    notes.append(f"Move it in steps shorter than {to_mm(length) / 2:g} mm, half its forward length: after a longer jump SolidWorks can turn it round."
                 + (" The curves were made from the path as it is now and do not follow when it is changed: delete them with the mates, and add this mate again." if out["curves"] else ""))
    out["note"] = " ".join(notes)
    if warnings:
        out["warning"] = " ".join(warnings)
    if not out["curves"]:
        del out["curves"]
    return out
