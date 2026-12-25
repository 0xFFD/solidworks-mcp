"""The selection in the SolidWorks window, and what a pixel of the last screenshot shows.

`Picture` is the way between pixels and the model; the screenshot tool leaves one here for every picture it takes."""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from . import geometry as g
from .com import SW, const_names, doc_kind, mm, to_mm
from .errors import SwError
from .registry import READ_ONLY, tool

Vec = list[float]

NEAR = 4  # pixels by which an edge or a corner may be missed
BACK = 10.0  # m in front of the model where the rays into it start
# SaveBMP fits this much of the window into a picture, about its middle: all of its height, and in width at least a
# letter page of that height (seen at 1.0 to 1.96 times as wide as high; it is not documented)
PAGE = 11 / 8.5


def _dot(a: Vec, b: Vec) -> float:
    return sum(x * y for x, y in zip(a, b))


# ---------------------------------------------------------------------------------------------- pictures


@dataclass
class Picture:
    """A screenshot, as plain numbers: which part of the window it shows, and how the window looked at the model."""

    document: str
    state: dict[str, Any]  # what must still hold for its pixels to mean the same (see state_of)
    captured: tuple[int, int]  # size of the capture it was cut from
    box: tuple[float, float, float, float]  # the part of the capture that is in the picture: left, top, right, bottom
    size: tuple[int, int]
    window: tuple[int, int] | None = None  # size of the model window, read when it is needed

    def _scale(self) -> float:
        """Pixels of the capture for each pixel of the window."""
        return min(self.captured[1] / self.window[1], self.captured[0] / (self.window[1] * PAGE))

    def pixel(self, p: Vec) -> tuple[float, float]:
        """Where a point of the model (m) lies in the picture."""
        a, s = self.state["view"], self._scale()
        out = []
        for i in range(2):
            window = sum(p[j] * a[3 * j + i] for j in range(3)) * a[12] + a[9 + i]
            taken = s * (window - self.window[i] / 2) + self.captured[i] / 2
            out.append((taken - self.box[i]) * self.size[i] / (self.box[2 + i] - self.box[i]))
        return out[0], out[1]

    def ray(self, x: float, y: float) -> tuple[Vec, Vec]:
        """The line of sight through a pixel: a point well in front of the model (m), and the direction into the screen."""
        a, s = self.state["view"], self._scale()
        q = []
        for i, v in enumerate((x, y)):
            taken = v * (self.box[2 + i] - self.box[i]) / self.size[i] + self.box[i]
            q.append((((taken - self.captured[i] / 2) / s + self.window[i] / 2) - a[9 + i]) / a[12])
        into = [a[2], a[5], a[8]]  # the window's axes run to the right, down and away from the viewer
        return [q[0] * a[3 * i] + q[1] * a[3 * i + 1] - BACK * into[i] for i in range(3)], into


LAST: Picture | None = None
WHY_NOT = "Take a screenshot first: pick reads the pixels of the last one."


def _view(doc: Any) -> Any:
    return SW.cast(doc.ActiveView, "IModelView")


def _section_open(doc: Any) -> bool:
    return SW.cast(doc.ModelViewManager, "IModelViewManager").GetSectionViewData("") is not None


def state_of(doc: Any) -> dict[str, Any]:
    """All that decides what a pixel shows. The update stamp counts only what needs a rebuild, so the view, the places of
    the components and what is hidden are looked at themselves."""
    view = _view(doc)
    out: dict[str, Any] = {
        "configuration": SW.cast(doc.ConfigurationManager.ActiveConfiguration, "IConfiguration").Name,
        "stamp": doc.GetUpdateStamp(),
        "view": [round(v, 9) for v in SW.cast(view.Transform, "IMathTransform").ArrayData],
        "frame": [view.FrameWidth, view.FrameHeight],
        "perspective": bool(view.HasPerspective()),
        "section": _section_open(doc),
    }
    if doc_kind(doc) == "part":
        out["shown"] = {b.Name: bool(b.Visible) for b in g.bodies(doc, hidden=True) + g.surface_bodies(doc, hidden=True)}
        return out
    out["shown"], out["places"], out["parts"] = {}, {}, {}
    for c in g.components(doc):
        name = c.Name2
        out["shown"][name] = c.GetSuppression2() != SW.C.swComponentSuppressed and not c.IsHidden(False)
        if out["shown"][name]:
            out["places"][name] = [round(v, 9) for v in SW.cast(c.Transform2, "IMathTransform").ArrayData]
            model = SW.cast(c.GetModelDoc2(), "IModelDoc2")
            if model is not None:  # none for a lightweight component, whose shape cannot be changed either
                out["parts"][name] = [model.GetUpdateStamp(), c.ReferencedConfiguration]
    return out


def what_changed(then: dict[str, Any], now: dict[str, Any]) -> str | None:
    """Why the pixels of a picture taken `then` do not mean the same `now`, None when they do."""
    differs = lambda key: sorted(n for n in then[key].keys() | now[key].keys() if then[key].get(n) != now[key].get(n))
    listed = lambda names: ", ".join(names[:5]) + (" and others" if len(names) > 5 else "")
    if then["configuration"] != now["configuration"]:
        return f"the configuration is now '{now['configuration']}'"
    if then["view"] != now["view"] or then["frame"] != now["frame"]:
        return "the view was turned, moved or zoomed, or its window has another size"
    if names := differs("shown"):
        return f"something was hidden or shown ({listed(names)})"
    if "places" in then and (names := differs("places")):
        return f"components were moved ({listed(names)})"
    if then["stamp"] != now["stamp"] or then.get("parts") != now.get("parts"):
        return "the model was changed"
    if then["perspective"] != now["perspective"] or then["section"] != now["section"]:
        return "the section view or the perspective was switched"
    return None


def remember(doc: Any, captured: tuple[int, int], box: tuple[float, float, float, float], size: tuple[int, int], cut: bool = False) -> Picture | None:
    """Keep what a screenshot shows for `pick`. A picture that cannot be read back later is no reason to fail now."""
    global LAST, WHY_NOT
    LAST = None
    if doc_kind(doc) == "drawing":
        WHY_NOT = "The last screenshot shows a drawing, and pick works in parts and assemblies. Take one of the model."
        return None
    if cut:
        WHY_NOT = "The last screenshot was cut open with section=, and what it shows cannot be picked. Take one without section."
        return None
    try:
        LAST = Picture(_name(doc), state_of(doc), captured, box, size)
    except Exception as e:  # noqa: BLE001
        WHY_NOT = f"The view of the last screenshot could not be read ({e}). Take another one."
    return LAST


def _name(doc: Any) -> str:
    return doc.GetPathName() or doc.GetTitle()


def window_size(doc: Any, folder: Path) -> tuple[int, int]:
    """Size of the model window in pixels: that of a capture made without giving one. The frame sizes of the view leave
    out the feature tree, which the picture runs on behind."""
    from PIL import Image as PILImage

    folder.mkdir(parents=True, exist_ok=True)
    file = folder / "_window.bmp"
    try:
        if not doc.SaveBMP(str(file), 0, 0):
            raise SwError("SolidWorks did not capture the view.")
        with PILImage.open(file) as im:
            return im.size
    finally:
        file.unlink(missing_ok=True)


# ---------------------------------------------------------------------------------------------- lines of sight


@dataclass
class Hit:
    depth: float  # m from the start of the ray
    point: Vec  # in the model, m
    entity: Any  # the face, or the edge or vertex when the ray meets just that
    component: str | None


def _doubles(values: list[float]) -> Any:
    import pythoncom
    from win32com.client import VARIANT

    return VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, values)


def _seen_bodies(doc: Any) -> list[tuple[list[Any], g.Placement | None, str | None]]:
    """The visible bodies: (bodies, how they are placed, component)."""
    if doc_kind(doc) == "part":
        return [(g.bodies(doc) + g.surface_bodies(doc), None, None)]
    out = []
    hidden: list[str] = []
    for c in sorted(g.components(doc), key=lambda c: c.Name2.count("/")):  # parents first: their parts are hidden with them
        if g.is_suppressed(c) or c.IsHidden(False) or any(c.Name2.startswith(h + "/") for h in hidden):
            hidden.append(c.Name2)
        elif here := [b for t in (0, 1) for b in SW.cast_all(c.GetBodies2(t), "IBody2") if b.Visible]:
            out.append((here, g.Placement(c), c.Name2))
    return out


def meets_box(start: Vec, way: Vec, box: list[float], pad: float = 1e-4) -> bool:
    """Whether a line passes through a box (its two corners, one after the other)."""
    lo, hi = -math.inf, math.inf
    for i in range(3):
        a, b = min(box[i], box[i + 3]) - pad - start[i], max(box[i], box[i + 3]) + pad - start[i]
        if abs(way[i]) < 1e-12:
            if a > 0 or b < 0:
                return False
            continue
        t0, t1 = sorted((a / way[i], b / way[i]))
        lo, hi = max(lo, t0), min(hi, t1)
    return lo <= hi


def first_hits(doc: Any, rays: list[tuple[Vec, Vec]]) -> list[Hit | None]:
    """What each line of sight (start, direction, m) meets first, None where it meets nothing. The selection, which
    belongs to the user, is not touched, as it would be by picking with SelectByRay."""
    best: list[Hit | None] = [None] * len(rays)
    for bodies, xf, component in _seen_bodies(doc):
        if not bodies:
            continue
        sent = [(i, xf.local(p), [_dot(d, axis) for axis in xf.R]) if xf else (i, p, d) for i, (p, d) in enumerate(rays)]
        if component:  # of the many parts of an assembly most are not where the rays go
            boxes = [list(b.GetBodyBox()) for b in bodies]
            sent = [r for r in sent if any(meets_box(r[1], r[2], box) for box in boxes)]
        if not sent:
            continue
        for ray, at, entity in ray_hits(doc, bodies, [(p, d) for _, p, d in sent]):
            i, at = sent[ray][0], xf.point(at) if xf else at
            depth = _dot([a - b for a, b in zip(at, rays[i][0])], rays[i][1])
            if best[i] is None or depth < best[i].depth - 1e-9:
                best[i] = Hit(depth, at, entity, component)
    return best


def ray_hits(doc: Any, bodies: list[Any], rays: list[tuple[Vec, Vec]]) -> list[tuple[int, list[float], Any]]:
    """Where rays (start, direction) meet bodies, all in the coordinates of the bodies (m): which ray, the point, and the face."""
    import pythoncom
    from win32com.client import VARIANT

    ext = SW.cast(doc.Extension, "IModelDocExtension")
    n = ext.RayIntersections(VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, [b._oleobj_ for b in bodies]), _doubles([c for p, _ in rays for c in p]),
                             _doubles([c for _, d in rays for c in d]), SW.C.swRayPtsOptsTOPOLS, 0.0, 0.0, True)
    found, entities = list(doc.GetRayIntersectionsPoints() or ()) if n else [], list(doc.GetRayIntersectionsTopology() or ()) if n else []
    width = len(found) // n if n else 0  # body, ray, kind of hit, x, y, z (and a normal when that is asked for)
    rows = [found[k * width:(k + 1) * width] for k in range(n)]
    return [(int(row[1]), list(row[3:6]), entities[k] if k < len(entities) else None) for k, row in enumerate(rows)]


# ---------------------------------------------------------------------------------------------- references


def _place(xf: g.Placement | None, p: Any) -> list[float]:
    return g._pt(xf.point(p) if xf else p)


def numbers(p: list[float]) -> str:
    """A point as it stands in a reference: '10,0,5.5'."""
    return ",".join(str(c).removesuffix(".0") for c in p)


def describe(doc: Any, kind: str, obj: Any, component: str | None, xf: g.Placement | None) -> dict:
    """A face, edge or vertex as list_faces and list_edges give it, with a reference that leads back to it."""
    if kind == "vertex":
        obj = SW.cast(obj, "IVertex")
        info = {"point": _place(xf, obj.GetPoint())}
        inside = info["point"]
    else:
        obj = SW.cast(obj, "IFace2" if kind == "face" else "IEdge")
        info = (g.face_info if kind == "face" else g.edge_info)(obj, 0, xf)
        del info["i"]
        inside = info["point" if kind == "face" else "mid"]
    at = f"{component}/" if component else ""
    ref = f"{kind}@{at}{numbers(inside)}"
    return {"reference": _checked(doc, kind, obj, info, ref, at, component, xf), **info}


def _checked(doc: Any, kind: str, obj: Any, info: dict, ref: str, at: str, component: str | None, xf: g.Placement | None) -> str | None:
    """The reference by point when it leads to the same face or edge, else the one by index (two bodies can touch there),
    None for what no reference reaches, such as a face of a surface body."""
    def same(other: Any) -> bool:
        if SW.app.IsSame(other, obj) == 1:
            return True
        again = {k: v for k, v in (g.face_info if kind == "face" else g.edge_info)(other, 0, xf).items() if k != "i"} if kind != "vertex" else None
        return again == info

    try:
        if same(g.resolve(doc, ref).obj):
            return ref
    except SwError:
        pass
    if kind == "vertex":
        return None
    items = (g.faces if kind == "face" else g.edges)(doc, component)
    return next((f"{kind}:{at}{i}" for i, x in enumerate(items) if SW.app.IsSame(x, obj) == 1), None)


# ---------------------------------------------------------------------------------------------- numbers in a picture

_MOST_LABELS = 60


@dataclass
class Label:
    text: dict[str, Any]  # what the number stands for
    spots: list[Vec]  # points (m) to put it at, the best first


def _spots(face: Any, xf: g.Placement | None) -> list[Vec]:
    """Points on a face: the one nearest its middle, then the middles of its largest shading triangles."""
    box = face.GetBox
    box = box() if callable(box) else box
    t = list(face.GetTessTriangles(True) or ())
    corners = sorted(([t[i:i + 3], t[i + 3:i + 6], t[i + 6:i + 9]] for i in range(0, len(t) - 8, 9)), key=lambda k: -abs(g._cross_size(k)))
    middles = [[(box[i] + box[i + 3]) / 2 for i in range(3)], *([sum(c[i] for c in k) / 3 for i in range(3)] for k in corners[:6])]
    points = [list(q)[:3] for m in middles if (q := face.GetClosestPointOn(*m)) is not None]
    return [xf.point(p) for p in points] if xf else points


def wanted_labels(doc: Any, what: str | list[str]) -> list[Label]:
    """What a screenshot is to number. Looked up before the picture is taken, so that a wrong reference changes nothing."""
    kind = doc_kind(doc)
    if kind == "drawing":
        raise SwError("labels are for pictures of parts and assemblies.")
    if _section_open(doc):
        raise SwError("A section view is open in the SolidWorks window, and what it has cut away cannot be told from what is there. Take the picture without labels.")
    if _view(doc).HasPerspective():
        raise SwError("The view is in perspective, for which labels cannot be placed. Switch perspective off in SolidWorks, or take the picture without labels.")
    if what == "components":
        if kind != "assembly":
            raise SwError("labels='components' is for assemblies; a part takes 'faces', 'holes' or a list of references.")
        return [Label({"reference": f"comp:{name}"}, _component_spots(bodies, xf)) for bodies, xf, name in _seen_bodies(doc)]
    if isinstance(what, str) and kind != "part":
        raise SwError(f"labels='{what}' is for parts. In an assembly use 'components', or a list of references such as ['face@Bracket-1/10,0,5'].")
    if what == "faces":
        out = []
        for f in g.faces(doc):
            info = g.face_info(f, 0)
            text = {"reference": f"face@{numbers(info['point'])}", **{k: info[k] for k in ("type", "radius", "hole") if k in info}}
            out.append((info["area_mm2"], Label(text, _spots(f, None))))
        return [label for _, label in sorted(out, key=lambda x: -x[0])]
    if what == "holes":
        from .tools_recognize import _read, _rounded, holes

        faces, edges = _read(g.bodies(doc), None)
        out = []
        for h in holes(faces, edges)[0]:
            wall = g.face_info(faces[h["face"]].obj, 0)["point"]
            size = {k: h[k] for k in ("kind", "diameter", "depth", "through", "wall_deg", "nearest_wall") if k in h}
            out.append(Label({"reference": f"face@{numbers(wall)}", **_rounded(size)}, [[mm(c) for c in h["at"]]]))
        return out
    return [Label({"reference": r}, _spots_of(doc, r)) for r in what]


def _component_spots(bodies: list[Any], xf: g.Placement | None) -> list[Vec]:
    faces = [f for b in bodies for f in SW.cast_all(b.GetFaces(), "IFace2")]
    each = [_spots(f, xf) for f in faces[::max(1, len(faces) // 12)][:12]]
    return [p for turn in itertools.zip_longest(*each) for p in turn if p is not None]  # the best one of every face first


def _spots_of(doc: Any, ref: str) -> list[Vec]:
    r = g.resolve(doc, ref)
    xf = g.placement(doc, g.component_of(ref))
    if r.kind == "face":
        return _spots(r.obj, xf)
    if r.kind == "edge":
        return [[mm(c) for c in g.edge_info(r.obj, 0, xf)["mid"]]]
    if r.kind == "vertex":
        p = list(r.obj.GetPoint())[:3]
        return [xf.point(p) if xf else p]
    if r.kind == "component":
        inside = [b for b in _seen_bodies(doc) if b[2] == r.obj.Name2 or b[2].startswith(r.obj.Name2 + "/")]
        return [p for bodies, place, _ in inside for p in _component_spots(bodies, place)]
    raise SwError(f"{ref} cannot be numbered in a picture: labels go on faces, edges, vertices and components ('comp:Name-1').")


def put_labels(doc: Any, picture: Picture, im: Any, labels: list[Label]) -> dict:
    """Draw a number on every label's first spot that nothing hides. Returns what the numbers stand for."""
    rays, whose = [], []
    into = picture.ray(0, 0)[1]
    for n, label in enumerate(labels):
        for spot in label.spots:
            x, y = picture.pixel(spot)
            if 0 <= x < picture.size[0] and 0 <= y < picture.size[1]:
                rays.append(([c - BACK * d for c, d in zip(spot, into)], into))
                whose.append((n, (x, y)))
    seen: dict[int, tuple[float, float]] = {}
    for (n, at), hit in zip(whose, first_hits(doc, rays) if rays else []):
        if n not in seen and (hit is None or hit.depth > BACK - 1e-5):  # nothing lies in front of it
            seen[n] = at
    shown = sorted(seen)[:_MOST_LABELS]
    _draw(im, [seen[n] for n in shown])
    out: dict[str, Any] = {"labels": {str(i + 1): labels[n].text for i, n in enumerate(shown)}}
    if missing := [labels[n].text["reference"] for n in range(len(labels)) if n not in shown]:
        out["not_labelled"] = {"count": len(missing), "why": "hidden, outside the picture" + (f", or beyond the {_MOST_LABELS} largest" if len(seen) > _MOST_LABELS else ""),
                               "references": missing[:20]}
    return out


def spread(points: list[tuple[float, float]], w: float, h: float, width: int, height: int) -> list[tuple[float, float]]:
    """Places for number boxes w by h, each on its point or, where another box is already, as near as there is room."""
    out: list[tuple[float, float]] = []
    for x, y in points:
        tries = [(x, y)] + [(x + k * (w + 4) * math.cos(a), y + k * (h + 4) * math.sin(a)) for k in range(1, 9) for a in (n * math.pi / 6 for n in range(12))]
        inside = [(min(max(u, w / 2), width - w / 2), min(max(v, h / 2), height - h / 2)) for u, v in tries]
        out.append(next((p for p in inside if all(abs(p[0] - q[0]) > w or abs(p[1] - q[1]) > h for q in out)), inside[0]))
    return out


def _draw(im: Any, points: list[tuple[float, float]]) -> None:
    from PIL import ImageDraw, ImageFont

    size = max(12, min(im.size) // 45)
    try:
        font = ImageFont.load_default(size=size)
    except TypeError:  # Pillow before 10.1 has one size only
        font = ImageFont.load_default()
    pen = ImageDraw.Draw(im)
    left, top, right, bottom = pen.textbbox((0, 0), "0" * len(str(len(points))), font=font)
    w, h = right - left + 8, bottom - top + 8
    places = spread(points, w, h, *im.size)
    for (x, y), (u, v) in zip(points, places):
        if math.dist((x, y), (u, v)) > 1:
            pen.line([x, y, u, v], fill=(255, 210, 0), width=2)
            pen.ellipse([x - 3, y - 3, x + 3, y + 3], fill=(255, 210, 0))
    for n, (u, v) in enumerate(places, 1):
        pen.rectangle([u - w / 2, v - h / 2, u + w / 2, v + h / 2], fill=(25, 25, 25), outline=(255, 210, 0))
        box = pen.textbbox((0, 0), str(n), font=font)
        pen.text((u - (box[0] + box[2]) / 2, v - (box[1] + box[3]) / 2), str(n), fill=(255, 255, 255), font=font)


# ---------------------------------------------------------------------------------------------- the tool


# what list_features and the other tools call the things that can be selected, by the names of swSelectType_e
_SELECTED = {
    "FACES": "face", "EDGES": "edge", "VERTICES": "vertex", "DATUMPLANES": "plane", "DATUMAXES": "axis", "DATUMPOINTS": "point", "COORDSYS": "coord",
    "SKETCHES": "sketch", "SKETCHSEGS": "sketch_segment", "EXTSKETCHSEGS": "sketch_segment", "SKETCHPOINTS": "sketch_point", "EXTSKETCHPOINTS": "sketch_point",
    "BODYFEATURES": "feature", "COMPONENTS": "component", "MATES": "mate", "SOLIDBODIES": "body", "SURFACEBODIES": "body",
    "DIMENSIONS": "dimension", "DRAWINGVIEWS": "view", "NOTES": "note",
}
_NAMED = {"plane": "plane", "axis": "axis", "point": "point", "coord": "coord", "sketch": "sketch", "feature": "feature", "mate": "feature"}


def selected_kind(number: int) -> str:
    """The word for a selection type, e.g. 'face'; for the rarer ones SolidWorks' own name."""
    names = [n.removeprefix("swSel") for n in const_names("swSel", number) if n.removeprefix("swSel").isupper()]
    return next((_SELECTED[n] for n in names if n in _SELECTED), names[0].lower() if names else f"type {number}")


@tool(READ_ONLY)
def selection(
    action: Annotated[Literal["read", "show", "clear", "pick"], Field(description="read: what is selected in the SolidWorks window; show: select refs there, so that the user sees them highlighted; clear: select nothing; pick: what lies at pixels of the last screenshot.")] = "read",
    refs: Annotated[list[str] | None, Field(description="show: what to highlight, e.g. ['face@10,0,5', 'comp:Bolt-2'].")] = None,
    zoom: Annotated[bool, Field(description="show: also zoom the SolidWorks window to it.")] = False,
    points: Annotated[list[list[float]] | None, Field(description="pick: pixels [[x, y], ...] of the last screenshot, counted from its upper left corner.")] = None,
    kind: Annotated[Literal["face", "edge", "vertex"], Field(description="pick: what to look for; edges and vertices may be missed by 4 pixels.")] = "face",
) -> dict:
    """Work together with the user on what they see. selection() reads what the user has selected in SolidWorks ('this
    hole', 'that edge') as references for the other tools; read it before other calls, as most of them clear the
    selection. selection(action='show', refs=[...]) highlights things in the user's window.
    selection(action='pick', points=[[412, 300]]) turns pixels of the last screenshot into face, edge or vertex references;
    it refuses when the model or the view has changed since that picture. Nothing in the model changes."""
    if refs is not None and action != "show" or zoom and action != "show":
        raise SwError("refs and zoom belong to action='show'.")
    if points is not None and action != "pick":
        raise SwError("points belongs to action='pick'.")
    if action == "show" and not refs:
        raise SwError("action='show' needs refs, e.g. ['face@10,0,5'].")
    if action == "pick":
        if not points or any(len(p) != 2 for p in points):
            raise SwError("action='pick' needs points=[[x, y], ...], pixels of the last screenshot.")
        return _pick(SW.active(), points, kind)
    doc = SW.active()
    if action == "read":
        return _selected(doc)
    if action == "clear":
        doc.ClearSelection2(True)
        return {"document": doc.GetTitle(), "count": 0}
    found = [g.resolve(doc, r) for r in refs]
    doc.ClearSelection2(True)
    for r in found:
        r.select(doc, append=True)
    if zoom:
        doc.ViewZoomToSelection()
    doc.GraphicsRedraw2()
    out: dict[str, Any] = {"document": doc.GetTitle(), "shown": [r.label for r in found]}
    count = SW.cast(doc.SelectionManager, "ISelectionMgr").GetSelectedObjectCount2(-1)
    if count != len(found):  # the same thing twice, for example: selecting it again takes it out
        out["warning"] = f"{count} of {len(found)} are selected; one that is named twice is taken out again."
    return out


def _selected(doc: Any) -> dict:
    sm = SW.cast(doc.SelectionManager, "ISelectionMgr")
    rows = [_selected_item(doc, sm, i) for i in range(1, sm.GetSelectedObjectCount2(-1) + 1)]
    out: dict[str, Any] = {"document": doc.GetTitle(), "count": len(rows), "items": rows}
    if not rows:
        out["hint"] = "Nothing is selected. Ask the user to click it in the SolidWorks window (Ctrl for several), then call this again."
    return out


def _selected_item(doc: Any, sm: Any, i: int) -> dict:
    kind = selected_kind(sm.GetSelectedObjectType3(i, -1))
    obj = sm.GetSelectedObject6(i, -1)
    said, name, *_ = sm.GetSelectionSpecification(i)
    row: dict[str, Any] = {"kind": kind, "reference": None}
    if said and name:
        row["name"] = name
    try:
        comp = SW.try_cast(c, "IComponent2") if (c := sm.GetSelectedObjectsComponent4(i, -1)) is not None else None
        if kind in ("face", "edge", "vertex"):
            row.update(_entity(doc, sm, i, kind, obj, comp))
        elif kind == "component":
            row.update(reference=f"comp:{comp.Name2}", name=comp.Name2)
        elif kind == "body":
            row["name"] = SW.cast(obj, "IBody2").Name
            row["reference"] = f"body:{row['name']}" if comp is None else None
        elif kind in ("sketch_segment", "sketch_point"):
            row.update(_sketch_part(doc, kind, obj))
        elif kind in _NAMED:
            row["name"] = SW.cast(obj, "IFeature").Name
            row["reference"] = f"{_NAMED[kind]}:{f'{comp.Name2}/' if comp else ''}{row['name']}"
            g.resolve(doc, row["reference"])
        elif kind == "dimension":
            row["name"] = SW.cast(SW.cast(obj, "IDisplayDimension").GetDimension2(0), "IDimension").FullName
        elif kind == "view":
            row["name"] = SW.cast(obj, "IView").GetName2()
        elif kind == "note":
            row["text"] = SW.cast(obj, "INote").GetText()
    except Exception as e:  # noqa: BLE001 - one odd item must not hide the others
        row.update(reference=None, note=f"It could not be read in full: {e}")
    return row


def _entity(doc: Any, sm: Any, i: int, kind: str, obj: Any, comp: Any) -> dict:
    """A selected face, edge or vertex. In a drawing it belongs to the model that the view shows."""
    out: dict[str, Any] = {}
    owner, name, xf = doc, comp.Name2 if comp else None, g.Placement(comp) if comp else None
    if doc_kind(doc) == "drawing":
        view = SW.cast(sm.GetSelectedObjectsDrawingView2(i, -1), "IView")
        if view is not None:
            out["view"] = view.GetName2()
            owner = SW.cast(view.ReferencedDocument, "IModelDoc2")
        shown = SW.try_cast(c, "IDrawingComponent") if (c := sm.GetSelectedObjectsComponent4(i, -1)) is not None else None
        if shown is not None and doc_kind(owner) == "assembly" and (inside := SW.cast(shown.Component, "IComponent2")) is not None:
            name, xf = inside.Name2, g.Placement(inside)
        elif doc_kind(owner) == "part":
            name = xf = None
    out.update(describe(owner, kind, obj, name, xf))
    if name:
        out["component"] = name
    clicked = sm.GetSelectionPoint2(i, -1)
    if clicked is not None and doc_kind(doc) != "drawing" and any(clicked):  # what a program selects has no place, or 0, 0, 0
        entity = SW.cast(obj, {"face": "IFace2", "edge": "IEdge", "vertex": "IVertex"}[kind])
        # a click may miss an edge by a few pixels: the place on the edge itself is meant
        on = entity.GetClosestPointOn(*(xf.local(clicked) if xf else list(clicked)[:3])) if kind != "vertex" else None
        if on is not None:
            out["clicked_at"] = _place(xf, on)
    return out


def _sketch_part(doc: Any, kind: str, obj: Any) -> dict:
    """A selected line, arc or point of a sketch, as list_sketch numbers it."""
    from .tools_sketch import _points, _segments, sketch_name

    item = SW.cast(obj, "ISketchSegment" if kind == "sketch_segment" else "ISketchPoint")
    sketch = SW.cast(item.GetSketch(), "ISketch")
    items = _segments(sketch) if kind == "sketch_segment" else _points(sketch)
    n = next((k for k, x in enumerate(items) if SW.app.IsSame(x, item) == 1), None)
    return {"sketch": sketch_name(doc, sketch), "reference": None if n is None else f"{'seg' if kind == 'sketch_segment' else 'pt'}:{n}"}


def _pick(doc: Any, points: list[list[float]], kind: str) -> dict:
    from .registry import app

    picture = LAST
    if picture is None:
        raise SwError(WHY_NOT)
    if picture.document != _name(doc):
        raise SwError(f"The last screenshot shows {Path(picture.document).name}, but {doc.GetTitle()} is active. Take a screenshot of it, or activate the other document.")
    if why := what_changed(picture.state, state_of(doc)):
        raise SwError(f"The last screenshot is out of date: {why}. Take a new one and pick in that.")
    if picture.state["perspective"]:
        raise SwError("The view is in perspective, for which pixels cannot be read back. Switch perspective off in SolidWorks and take a new screenshot.")
    if picture.state["section"]:
        raise SwError("A section view is open in the SolidWorks window, and what it has cut away cannot be told from what is there. Close it and take a new screenshot.")
    w, h = picture.size
    if off := [p for p in points if not (0 <= p[0] <= w and 0 <= p[1] <= h)]:
        raise SwError(f"{off[0]} lies outside the last screenshot, which is {w} x {h} pixels.")
    if picture.window is None:
        picture.window = window_size(doc, app().settings.workspace / "screenshots")
    found = (_faces_at if kind == "face" else _borders_at)(doc, picture, points, kind)
    return {"document": doc.GetTitle(), "picks": [{"pixel": p, "hit": False} if f is None else {"pixel": p, "hit": True, **f} for p, f in zip(points, found)]}


def _facing(hit: Hit | None) -> Any:
    """The face of a hit; None when the ray met just an edge or a corner."""
    return SW.try_cast(hit.entity, "IFace2") if hit is not None and hit.entity is not None else None


def _faces_at(doc: Any, picture: Picture, points: list[list[float]], kind: str) -> list[dict | None]:
    around = [(0.0, 0.0)] + [(0.3 * a, 0.3 * b) for a in (-1, 1) for b in (-1, 1)]  # a ray can meet exactly an edge: then its neighbours tell
    hits = first_hits(doc, [picture.ray(x + a, y + b) for x, y in points for a, b in around])
    out: list[dict | None] = []
    for n in range(len(points)):
        hit = next((x for x in hits[n * len(around):(n + 1) * len(around)] if _facing(x) is not None), None)
        out.append(None if hit is None else _described(doc, kind, _facing(hit), hit.component) | {"point": [round(to_mm(c), 3) + 0.0 for c in hit.point]})
    return out


def _described(doc: Any, kind: str, obj: Any, component: str | None) -> dict:
    row = describe(doc, kind, obj, component, g.placement(doc, component))
    return {"reference": row.pop("reference"), **({"component": component} if component else {}), **row}


def _borders_at(doc: Any, picture: Picture, points: list[list[float]], kind: str) -> list[dict | None]:
    """The edge or corner nearest to each pixel: among those of the faces seen there, so that none behind them is taken."""
    around = [(0.0, 0.0)] + [(r * math.cos(n * math.pi / 4), r * math.sin(n * math.pi / 4)) for r in (NEAR / 2, NEAR) for n in range(8)]
    hits = first_hits(doc, [picture.ray(x + a, y + b) for x, y in points for a, b in around])
    out: list[dict | None] = []
    for n, (x, y) in enumerate(points):
        faces: list[tuple[Any, Hit]] = []
        for hit in hits[n * len(around):(n + 1) * len(around)]:
            face = _facing(hit)
            if face is not None and not any(SW.app.IsSame(face, f) == 1 and hit.component == h.component for f, h in faces):
                faces.append((face, hit))
        start, into = picture.ray(x, y)
        near = []
        for face, hit in faces:
            xf = g.placement(doc, hit.component)
            for e in SW.cast_all(face.GetEdges(), "IEdge"):
                for obj, at in _close_to(e, kind, hit.point, start, into, xf):
                    if (d := math.dist(picture.pixel(at), (x, y))) <= NEAR:
                        near.append((d, len(near), obj, at, hit.component))
        near.sort(key=lambda c: c[:2])
        clear = first_hits(doc, [([c - BACK * d for c, d in zip(at, into)], into) for _, _, _, at, _ in near]) if near else []
        best = next((c for c, over in zip(near, clear) if over is None or over.depth > BACK - 1e-5), None)
        out.append(None if best is None else _described(doc, kind, best[2], best[4]) | {"pixels_away": round(best[0], 1)})
    return out


def _close_to(edge: Any, kind: str, seen: Vec, start: Vec, into: Vec, xf: g.Placement | None) -> list[tuple[Any, Vec]]:
    """The place of an edge nearest to a line of sight, or its two corners: [(edge or vertex, point in the model, m)]."""
    if kind == "vertex":
        ends = [SW.cast(v, "IVertex") for v in (edge.GetStartVertex(), edge.GetEndVertex()) if v is not None]
        return [(v, xf.point(p) if xf else p) for v in ends for p in [list(v.GetPoint())[:3]]]
    p = q = seen
    for _ in range(6):  # from the line to the edge and back: every turn comes closer
        found = edge.GetClosestPointOn(*(xf.local(p) if xf else p))
        if found is None:
            return []
        q = xf.point(list(found)[:3]) if xf else list(found)[:3]
        t = _dot([a - b for a, b in zip(q, start)], into)
        p = [a + t * b for a, b in zip(start, into)]
    return [(edge, q)]
