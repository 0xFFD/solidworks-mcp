"""What a drawing sheet check, texts with leaders, notes, weld symbols and views need that no SolidWorks is asked for."""

from __future__ import annotations

import contextlib
import inspect
import math
import random
from types import SimpleNamespace

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest

from solidworks_mcp import shapes, tools_inspect
from solidworks_mcp import tools_check as tc
from solidworks_mcp import tools_drawing as td
from solidworks_mcp.com import SW, SolidWorks
from solidworks_mcp.errors import SwError

# ------------------------------------------------------------------------------------------ a drawing without SolidWorks (metres)


class Constants(dict):
    """SolidWorks' constants, each a number of its own where the test does not give one."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return self.setdefault(name, 1000 + len(self))


C = Constants()


def rows(b):
    """The four sides of a box as lines."""
    corners = tc.upright(*b)
    return list(zip(corners, corners[1:] + corners[:1]))


class Annotation:
    """An annotation with its lower left corner at `at`, where its texts are written; `lines`, which can depend on that place,
    `heads` (tip, direction), which can as well, and `arcs` (centre, start) are what else it draws. `angle` is that of its texts at a place."""

    Visible, arcs, angle = 1, (), staticmethod(lambda x, y: 0.0)

    def __init__(self, name, kind, at=(0.0, 0.0), texts=(), lines=(), heads=(), owner=None, of=None):
        self.name, self.kind, self.pos, self.texts, self.lines, self.heads, self.OwnerType, self.of = name, kind, at, texts, lines, heads, owner, of
        self.dangling, self.legs = False, []

    GetName = lambda s: s.name
    GetType = lambda s: s.kind
    IsDangling = lambda s: s.dangling
    GetPosition = lambda s: (*s.pos, 0.0)
    GetSpecificAnnotation = lambda s: s.of or s
    GetLeaderCount = lambda s: len(s.legs)
    GetLeaderPointsAtIndex = lambda s, i: s.legs[i]
    GetAttachedEntities3 = lambda s: ["edge"]

    def SetPosition2(self, x, y, z):
        self.pos = (x, y)
        return True

    def GetDisplayData(self):
        (x, y), texts, (heads, lines) = self.pos, self.texts, (d(*self.pos) if callable(d) else d for d in (self.heads, self.lines))
        return SimpleNamespace(
            GetTextCount=lambda: len(texts), GetTextAtIndex=lambda i: texts[i], GetTextPositionAtIndex=lambda i: (x, y, 0), GetTextHeightAtIndex=lambda i: 0.0035,
            GetTextAngleAtIndex=lambda i: self.angle(x, y), GetTextRefPositionAtIndex=lambda i: 1, GetTextFontAtIndex=lambda i: "Arial", GetLineCount=lambda: len(lines),
            GetLineAtIndex3=lambda i: (0, 0, 0, 0, *lines[i][0], 0, *lines[i][1], 0), GetArrowHeadCount=lambda: len(heads), GetArrowHeadAtIndex2=lambda i: (*heads[i][0], 0, *heads[i][1], 0),
            GetArcCount=lambda: len(self.arcs), GetArcAtIndex2=lambda i: (0, 0, 0, 0, *self.arcs[i][1], 0, *self.arcs[i][1], 0, *self.arcs[i][0], 0, 0, 0, 1, 1))


class Note(Annotation):
    """A note 30 x 4 mm, of the sheet itself unless it has another owner."""

    GetAnnotation = lambda s: s
    GetBalloonStyle = lambda s: C.swBS_None
    GetText = lambda s: s.texts[0]
    GetExtent = lambda s: (*s.pos, 0, s.pos[0] + 0.03, s.pos[1] + 0.004, 0)

    def __init__(self, text, x, y, owner=None):
        super().__init__(text, C.swNote, (x, y), (text,), owner=owner or C.swAnnotationOwner_DrawingSheet)
        self.PropertyLinkedText = ""


class Dimension:
    """A dimension and its display in one; `value` can differ by configuration."""

    Diametric, MarkedForDrawing, ShowDimensionValue = True, True, False  # the last: in a callout, whether it is of a hole that was cut
    GetType = lambda s: s.kind  # the kinds of a dimension and of its display have different numbers
    GetAnnotation = lambda s: s.annotation
    GetDimension2 = lambda s, i: s
    IsHoleCallout = lambda s: s.sizes is not None
    GetPrimaryPrecision2 = lambda s: 2

    def __init__(self, name, value, kind="swLinearDimension", tolerance=0, sizes=None, text="80", **drawn):
        self.name, self.value, self.kind, self.sizes = name, value, getattr(C, kind), sizes
        self.FullName, self.Tolerance = name if name.count("@") > 1 else f"{name}@p.Part", SimpleNamespace(Type=tolerance or C.swTolNONE)
        self.annotation = Annotation(name, C.swDisplayDimension, texts=(text,), of=self, **drawn)

    def GetSystemValue3(self, which, names):
        return (self.value[names[0]] if names and isinstance(self.value, dict) else self.value,)

    SystemValue = property(lambda s: s.value)


def upright_dimension(name, x, low, high):
    """A vertical dimension at x, 8 mm beside a view."""
    lines = [((x, low), (x, high)), ((x - 0.008, low), (x + 0.001, low)), ((x - 0.008, high), (x + 0.001, high))]
    return Dimension(name, 0.08, at=(x + 0.001, (low + high) / 2), lines=lines, heads=[((x, low), (0, -1)), ((x, high), (0, 1))])


def level_dimension(name, y, low, high, foot):
    """A horizontal dimension with its line at y, its text on the line and its extension lines from `foot`; it can be moved up and down."""
    return Dimension(name, high - low, at=((low + high) / 2, y), heads=lambda _, y: [((low, y), (-1, 0)), ((high, y), (1, 0))],
                     lines=lambda _, y: [((low, foot), (low, y)), ((high, foot), (high, y)), ((low, y), (high, y))])


def diameter(name, feature, at):
    """The diameter of a hole at `feature` (sheet), its leader from there to the near end of the text, which is 6.3 mm wide."""
    return Dimension(name, 0.008, "swDiameterDimension", at=at, text="Ø8", heads=[(feature, (0, 1))],
                     lines=lambda x, y: [(feature, (x if x > feature[0] else x + 0.0042, y + 0.00175))])


class View:
    """A view: what the model covers, and an outline with 5 mm of air round it."""

    def __init__(self, name, box, annotations=(), scale=1.0, kind=None, model=None, configuration="Default", base=None, orientation="*Front"):
        self.Name, self.box, self.ScaleDecimal, self.Type = name, box, scale, kind or C.swDrawingStandardView
        self.annotations = [a.annotation if isinstance(a, Dimension) else a for a in annotations]
        self.ReferencedDocument, self.ReferencedConfiguration, self.base, self.orientation, self.next = model, configuration, base, orientation, None
        self.dims = [a for a in annotations if isinstance(a, Dimension)]
        self.ModelToViewTransform = SimpleNamespace(ArrayData=(1, 0, 0, 0, 1, 0, 0, 0, 1, *box[:2], 0, scale))
        self.Position = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2

    GetAnnotations = lambda s: s.annotations
    GetOutline = lambda s: (s.box[0] - 0.005, s.box[1] - 0.005, s.box[2] + 0.005, s.box[3] + 0.005)
    GetNextView = lambda s: s.next
    GetBaseView = lambda s: s.base
    GetOrientationName = lambda s: s.orientation
    GetReferencedModelName = lambda s: s.ReferencedDocument.path if s.ReferencedDocument else ""

    def GetPolylines7(self, option, _):
        """As SolidWorks has them: at the size of the model, round the view's position."""
        def at(p):
            return [(c - o) / self.ScaleDecimal for c, o in zip(p, self.Position)]

        return None, [n for a, b in rows(self.box) for n in (0, 0, 0, 0, 0, 0, 0, 0, 2, *at(a), 0, *at(b), 0)]


class Drawing:
    """A drawing of one A3 sheet."""

    Extension = SimpleNamespace(GetUserPreferenceInteger=lambda pref, option: 1)

    def __init__(self, views, notes=(), scale=(1, 1)):
        self.views = views
        for a, b in zip(views, [*views[1:], None]):
            a.next = b
        self.sheet = SimpleNamespace(GetName=lambda: "Sheet1", GetProperties2=lambda: (0, 0, *scale, 0, 0.42, 0.297, 0), GetViews=lambda: views)
        self.first = SimpleNamespace(Name="Sheet1", GetNotes=lambda: notes, GetNoteCount=lambda: len(notes), GetTableAnnotations=lambda: [], GetNextView=lambda: views[0] if views else None)

    GetFirstView = lambda s: s.first
    GetCurrentSheet = lambda s: s.sheet
    GetSheetNames = lambda s: ["Sheet1"]
    GetViews = lambda s: [[s.first, *s.views]]
    GraphicsRedraw2 = lambda s: None


class Feature:
    """A feature with the sketches in it, whose dimensions are among its own; `off` are the configurations it is suppressed in."""

    def __init__(self, name, dims=(), off=(), active="Default", sketches=(), kind="Cut", parents=()):
        self.Name, self.dims, self.off, self.active, self.subs, self.kind, self.parents, self.owner = name, [*(d for s in sketches for d in s.dims), *dims], off, active, sketches, kind, parents, None
        for s in sketches:
            s.owner = self

    GetTypeName2 = lambda s: s.kind
    GetOwnerFeature = lambda s: s.owner
    GetParents = lambda s: s.parents
    IsSuppressed = lambda s: s.active in s.off
    IsSuppressed2 = lambda s, which, names: [n in s.off for n in sorted(names)]  # in an order of its own
    GetFirstDisplayDimension = lambda s: s.dims[0] if s.dims else None
    GetNextDisplayDimension = lambda s, d: s.dims[s.dims.index(d) + 1] if d is not s.dims[-1] else None
    GetFirstSubFeature = lambda s: s.subs[0] if s.subs else None
    GetNextSubFeature = lambda s: s.owner.subs[s.owner.subs.index(s) + 1] if s is not s.owner.subs[-1] else None


class Part(SimpleNamespace):
    """A model that is drawn: its file, and its features (or what a Feature is made from)."""

    def __init__(self, path="p.sldprt", kind="part", features=(), active="Default"):
        super().__init__(path=path, kind=kind, features=[f if isinstance(f, Feature) else Feature(*f, active=active) for f in features])


@pytest.fixture
def paper(monkeypatch):
    """Checks a drawing of stand-ins; paper(views, notes, scale=...) gives the answer of drawing_check."""
    C.clear()
    monkeypatch.setattr(SW, "_C", C)
    monkeypatch.setattr(SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(SW, "cast_all", lambda objs, iface: list(objs or []))
    monkeypatch.setattr(SW, "drawing", lambda doc: doc)
    monkeypatch.setattr(tc, "_text_width", lambda font, text: 0.45 * len(text))
    monkeypatch.setattr(tc, "doc_kind", lambda model: model.kind)
    monkeypatch.setattr(tc.g, "iter_features", lambda model: iter(model.features))
    monkeypatch.setattr(tools_inspect, "_name_array", list)
    monkeypatch.setattr(td, "_view_dims", lambda view: [(d.name, d, d) for d in view.dims])

    def check(views, notes=(), **sheet):
        monkeypatch.setattr(SW, "active", lambda kind=None: Drawing(views, notes, **sheet))
        return tc.drawing_check("active")

    return check


def told(answer):
    return [p["kind"] for p in answer["problems"]]


# ------------------------------------------------------------------------------------------ the tests


def _leaders(items, spots, outline):
    """Leader from each feature to the near side of its text, and the text's box."""
    out = []
    for name, feature, w, h in items:
        if name in spots:
            x, y = spots[name]
            out.append((feature, (x if x > outline[2] else x + w, y + h / 2), (x, y, x + w, y + h)))
    return out


def _clear(items, spots, outline):
    lines = _leaders(items, spots, outline)
    pairs = [(a, b) for i, a in enumerate(lines) for b in lines[:i]]
    assert not any(shapes.lines_cross(a[0], a[1], b[0], b[1]) for a, b in pairs)
    assert not any(a[2][0] < b[2][2] and b[2][0] < a[2][2] and a[2][1] < b[2][3] - 1e-9 and b[2][1] < a[2][3] - 1e-9 for a, b in pairs)


def test_labels_stand_in_the_order_of_their_features():
    outline, area = (0.0, 0.0, 0.1, 0.04), (-0.05, -0.05, 0.2, 0.09)
    items = [(n, (x, y), 0.02, 0.004) for n, x, y in (("mid", 0.09, 0.02), ("low", 0.08, 0.01), ("high", 0.085, 0.03), ("west", 0.02, 0.02))]
    spots = shapes.place_labels(items, outline, area, [])
    assert spots == {"low": pytest.approx((0.11, 0.008)), "mid": pytest.approx((0.11, 0.018)), "high": pytest.approx((0.11, 0.028)), "west": pytest.approx((-0.03, 0.018))}
    level = [("near", (0.09, 0.02), 0.02, 0.004), ("far", (0.06, 0.02), 0.02, 0.004)]  # two at the same height share it out
    spots = shapes.place_labels(level, outline, area, [])
    _clear(level, spots, outline)
    assert sorted(y for _, y in spots.values()) == pytest.approx([0.0145, 0.0215])


def test_labels_go_where_there_is_room():
    outline, area = (0.0, 0.0, 0.1, 0.04), (-0.05, -0.05, 0.2, 0.09)
    item = ("a", (0.09, 0.02), 0.02, 0.004)
    assert shapes.place_labels([item], outline, area, [(0.105, 0.0, 0.15, 0.04)])["a"][0] == pytest.approx(-0.03)  # a view stands on the right
    assert shapes.place_labels([item], outline, area, [(0.105, 0.03, 0.15, 0.06)])["a"] == pytest.approx((0.11, 0.018))  # only above
    assert shapes.place_labels([item], outline, (-0.02, -0.05, 0.12, 0.09), []) == {}  # neither side is wide enough
    crowd = [(str(i), (0.09 - i * 0.001, 0.02), 0.02, 0.01) for i in range(16)]  # eleven texts, 13 mm apart, fit into the 140 mm of a side
    spots = shapes.place_labels(crowd, outline, area, [])
    _clear(crowd, spots, outline)
    assert len(spots) == 16 and sum(x < 0 for x, _ in spots.values()) == 5 and spots["15"][0] < 0


def test_labels_of_random_views_never_cross():
    rnd = random.Random(4)
    outline, area = (0.1, 0.1, 0.22, 0.18), (0.04, 0.08, 0.28, 0.2)
    total = left_out = 0
    for _ in range(300):
        items = [(str(i), (rnd.uniform(0.1, 0.22), rnd.uniform(0.1, 0.18)), rnd.uniform(0.012, 0.04), rnd.choice((0.0035, 0.007, 0.0105))) for i in range(rnd.randint(2, 12))]
        spots = shapes.place_labels(items, outline, area, [])
        _clear(items, spots, outline)
        total, left_out = total + len(items), left_out + len(items) - len(spots)
    assert total > 1500 and left_out == 0


def test_texts_spread_with_the_least_move():
    assert shapes.spread([5, 5], [2, 2], 0, 100, 1) == pytest.approx([2.5, 5.5])
    assert shapes.spread([1, 50], [4, 4], 0, 100, 1) == pytest.approx([0, 48])
    assert shapes.spread([0, 0, 0], [4, 4, 4], 0, 14, 1) == pytest.approx([0, 5, 10])
    assert shapes.spread([99, 99], [4, 4], 0, 100, 1) == pytest.approx([91, 96])
    assert shapes.spread([5, 5], [4, 4], 0, 8, 1) is None


def test_boxes_and_lines_on_the_sheet():
    box = tc.upright
    assert tc.depth(box(0, 0, 10, 5), box(9, 4, 15, 8)) == pytest.approx(1)
    assert tc.depth(box(0, 0, 10, 5), box(10.1, 0, 12, 5)) == pytest.approx(-0.1)
    assert tc.depth(box(0, 0, 10, 5), box(2, 1, 4, 2)) == pytest.approx(1)  # one within the other: its height
    turned = ((5, 0), (10, 5), (5, 10), (0, 5))  # a square on its corner: its upright bounds would touch the other box
    assert tc.depth(turned, box(0, 0, 2, 2)) < 0 < tc.depth(turned, box(0, 0, 3, 3))
    assert tc.crossing(((0, 0), (10, 10)), ((0, 10), (10, 0))) == pytest.approx((5, 5))
    assert tc.crossing(((0, 0), (10, 10)), ((11, 0), (20, 0))) is None
    assert tc.crossing(((0, 0), (10, 0)), ((5, 0), (5, 5))) is None  # it ends on the other
    assert tc.crossing(((0, 0), (10, 0)), ((5, -0.0002), (5, 5))) is None  # or goes 0.2 mm (of 0.3) past it
    assert tc.crossing(((0, 0), (10, 0)), ((0, 1), (10, 1))) is None
    assert tc.inside(((-5, 1), (15, 1)), box(0, 0, 10, 2), 0) == pytest.approx(10)
    assert tc.inside(((-5, 1), (15, 1)), box(0, 0, 10, 2), 0.5) == pytest.approx(9)
    assert tc.inside(((-5, 0), (15, 0)), box(0, 0, 10, 2)) == 0  # along its lower edge
    assert tc.inside(((3, -5), (3, 1)), box(0, 0, 10, 2), 0) == pytest.approx(1)
    assert tc.inside(((20, 0), (30, 5)), box(0, 0, 10, 2)) == 0


def test_clashes_are_told_once_for_each_pair():
    text = lambda x, y: [tc.upright(x, y, x + 0.01, y + 0.003)]
    a = tc.Item("V", "A", text(0, 0), [((0.02, 0.02), (0.01, 0.0015))])
    b = tc.Item("V", "B", text(0.009, 0.002), [((0.03, 0.03), (0.019, 0.0035))])
    c = tc.Item("V", "C", text(0.03, 0), [((0.0, 0.02), (0.03, 0.0015))])  # from the left of A's feature to the right
    d = tc.Item("", "D", text(0.05, 0), thin=[((0.0, 0.001), (0.05, 0.001))])
    assert [(k, w) for k, _, w, *_ in tc.clashes([a, b])] == [("text_overlap", "A and B lie on each other by 1.0 mm")]
    kind, view, what, at, pair = tc.clashes([a, c])[0]
    assert pair == [a, c]
    assert (kind, view, what) == ("leader_crossing", "V", "the leaders or dimension lines of A and C cross")
    assert at[1] == pytest.approx(0.02 - 0.0185 / 0.03 * at[0])  # on the leader of C
    assert [(k, w) for k, _, w, *_ in tc.clashes([a, d])] == [("line_through_text", "a line of D runs through A")]
    assert tc.clashes([c, d])[0][0] == "line_through_text" and tc.clashes([a]) == []
    edge = {"V": [((0.005, -0.01), (0.005, 0.01))]}
    assert tc.clashes([a, c], edge)[-1][:3] == ("line_through_text", "V", "an edge of the part runs through A")
    assert [w for _, _, w, *_ in tc.clashes([b], printed=[a, d])] == ["A and B lie on each other by 1.0 mm"]  # A and D, both of the format, are not compared
    assert [tc.burden(i, o) for i, o in ((a, [b]), (a, [c]), (a, [d]), (d, [a]), (a, []))] == [2, 1, 2, 1, 0]


def test_lines_on_top_of_each_other():
    a = ((0.10, 0.17), (0.16, 0.17))
    assert tc.shared(a, ((0.20, 0.17), (0.11, 0.1702))) == pytest.approx((0.135, 0.17))
    assert tc.shared(a, ((0.12, 0.17), (0.13, 0.17))) == pytest.approx((0.125, 0.17))
    for other in (((0.16, 0.17), (0.20, 0.17)), ((0.1, 0.171), (0.16, 0.171)), ((0.13, 0.16), (0.13, 0.18)), ((0.18, 0.17), (0.20, 0.17))):  # end to end, beside, across, away
        assert tc.shared(a, other) is None and tc.shared(other, a) is None
    text = lambda x, y: tc.upright(x - 0.004, y, x + 0.004, y + 0.004)
    tips = [(0.105, 0.17), (0.1, 0.17)]
    for box, to in ((text(0.1025, 0.171), 0.105), (text(0.12, 0.171), 0.12), (text(0.12, 0.19), 0.105)):  # between the arrows, beside them, away on a leader
        assert sorted(tc.row_of(tips, [box])) == [(0.1, 0.17), pytest.approx((to, 0.17))]
    assert tc.row_of(tips[:1], []) is None


def test_two_dimensions_in_one_row_are_found(paper):
    """Their texts stand apart, so that no line runs through one. The sizes of a chain only meet, though the arrows of a short one stand outside."""
    size = lambda name, low, high, y=0.21, foot=0.2: level_dimension(name, y, low, high, foot)
    r = paper([View("V1", A4, [size("D1@S", 0.05, 0.09), size("D2@S", 0.055, 0.14)])])
    assert told(r) == ["leader_crossing"] and "the dimension lines of D1@S" in r["problems"][0]["what"] and r["problems"][0]["what"].endswith("run on top of each other")
    assert r["problems"][0]["at"] == [72.5, 210.0] and "arrange=true" in r["problems"][0]["fix"]
    r = paper([View("V1", A4, [size("D1@S", 0.05, 0.09)]), View("V2", (0.05, 0.22, 0.15, 0.27), [size("D2@S", 0.055, 0.14, foot=0.22)])])
    assert told(r) == ["leader_crossing"]
    short = size("D3@S", 0.09, 0.095)
    short.annotation.lines = lambda x, y: [((0.084, y), (0.09, y)), ((0.095, y), (0.101, y)), ((0.09, 0.2), (0.09, y)), ((0.095, 0.2), (0.095, y))]
    short.annotation.texts = ()
    assert paper([View("V1", A4, [size("D1@S", 0.05, 0.09), short, size("D2@S", 0.095, 0.14)])])["ok"] is True
    assert paper([View("V1", A4, [size("D1@S", 0.05, 0.09), size("D2@S", 0.055, 0.14, y=0.218)])])["ok"] is True


def test_every_kind_of_dimension_is_looked_at(paper):
    """An angle, a chamfer or the length of an arc has no dimension line to compare with others, but its text can lie on something."""
    for kind in ("swAngularDimension", "swChamferDimension", "swArcLengthDimension", "swOrdinateDimension", "swDiameterDimension", "swLinearDimension"):
        one = Dimension("D1@S", 0.8, kind, text="45", at=(0.1, 0.25))
        assert paper([View("V1", A4, [one])])["ok"] is True, kind
        r = paper([View("V1", A4, [one])], [Note("FIRST", 0.1, 0.25)])
        assert told(r) == ["text_overlap"], kind


def test_box_of_a_text():
    turned = tc.text_box("25", (10, 20), 3, math.pi / 2, 1, 6)  # reads upwards, held at its lower left corner
    assert tc.bounds(turned) == pytest.approx((7, 20, 10, 26))
    assert tc.bounds(tc.text_box("25", (10, 20), 3, 0, 1, 6)) == pytest.approx((10, 20, 16, 23))
    assert tc.bounds(tc.text_box("25", (10, 20), 3, 0, 2, 6)) == pytest.approx((7, 18.5, 13, 21.5))  # by its middle
    assert tc.bounds(tc.text_box("25", (10, 20), 3, 0, 3, 6)) == pytest.approx((4, 17, 10, 20))  # by its upper right corner


def test_dimension_line_and_extension_line():
    assert tc.on_arrow(((0, 0), (0.05, 0)), (0.05, 0), (1, 0))
    assert tc.on_arrow(((0, 0), (0.05, 0)), (0, 0), (-1, 0))
    assert not tc.on_arrow(((0.05, -0.01), (0.05, 0.002)), (0.05, 0), (1, 0))  # the arrow only ends at this one
    assert not tc.on_arrow(((0, 0.001), (0.05, 0.001)), (0.05, 0), (1, 0))
    assert not tc.on_arrow(((0, 0), (0, 0)), (0, 0), (1, 0))


def test_empty_fields_of_a_title_block():
    assert tc.empty_fields("", '$PRPSHEET:"Description"') == ["Description"]
    assert tc.empty_fields("BRACKET", '$PRPSHEET:"Description"') == []
    assert tc.empty_fields("REV", 'REV $PRPSHEET:"Revision"') == ["Revision"]
    assert tc.empty_fields("SCALE 1:2", 'SCALE $PRP:"SW-Sheet Scale"') == []
    assert tc.empty_fields("DRAWN", "DRAWN") == [] == tc.empty_fields("", "")
    assert tc.empty_fields("1 /", '$PRP:"SW-Current Sheet" / $PRP:"Total"') == []  # one of them has a value


def test_scale_in_words():
    assert tc.scale_shown(2, ["DETAIL B\nSCALE 2 : 1"]) and tc.scale_shown(0.4, ["1:2.5"]) and tc.scale_shown(0.4, ["1 : 2,5"])
    assert not tc.scale_shown(2, ["SECTION A-A", "SCALE 1:2", "RATIO 3:0"])


def test_notes_need_a_text_or_a_flag():
    for given in ({}, {"text": " "}, {"text": "DEBURR", "flag": 3}):
        with pytest.raises(SwError, match="Give text, or flag"):
            td.add_note(**given)
    for given in ({"attach": "edge@0,0,0"}, {"view": "Drawing View1"}):
        with pytest.raises(SwError, match="view and attach go together"):
            td.add_note("DEBURR", **given)


def test_sizes_of_welds():
    assert td._weld_side(True, "fillet", "z5", "3x50(100)") == ("z5", "<WELD-FILL>", "3x50(100)")
    assert td._weld_side(True, "fillet", " a4 ", "") == ("a4", "<WELD-FILL>", "") and td._weld_side(True, "fillet", "s8a6", "")[0] == "s8a6"
    assert td._weld_side(False, "fillet", "1/4", "2-4") == ("1/4", "<AWLD-FILL>", "2-4") and td._weld_side(False, "v", "", "")[1] == "<AWLD-GV>"
    with pytest.raises(SwError, match="'z5' for the leg or 'a5' for the throat"):
        td._weld_side(True, "fillet", "5", "")
    with pytest.raises(SwError, match="needs its size"):
        td._weld_side(False, "fillet", "", "")
    with pytest.raises(SwError, match="no flare_v weld in the ISO symbols"):
        td._weld_side(True, "flare_v", "", "")
    with pytest.raises(SwError, match="weld must be one of fillet"):
        td._weld_side(True, "filet", "z5", "")


def test_size_of_a_hole_callout():
    """A tolerance goes on the first diameter, or on the one size that is named."""
    from solidworks_mcp.callout import choose

    bore = ["thru hole diameter", "counterbore diameter", "counterbore depth"]
    assert choose(bore, None) == 0 and choose(bore, "Counterbore_Depth") == 2 and choose(bore, "depth") == 2
    for names, wanted in ((bore, "diameter"), (bore, "countersink"), (["thread depth"], None)):
        with pytest.raises(SwError, match="It has: "):
            choose(names, wanted)


def test_crop_outline():
    """A crop is a circle or a closed outline in sheet mm; false shows the view whole."""
    from solidworks_mcp.tools_drawing import _crop_outline

    assert _crop_outline(False) is None and _crop_outline([100, 50, 20]) == (0.1, 0.05, 0.02)
    square = [[0, 0], [10, 0], [10, 10], [0, 10]]
    assert _crop_outline(square) == _crop_outline(square + [[0, 0]]) == [(0, 0), (0.01, 0), (0.01, 0.01), (0, 0.01)]
    for wrong in (True, [1, 2], [1, 2, 0], [[0, 0], [1, 1]], [[0, 0], [10, 10], [10, 0], [0, 10]], [[0, 0], [0, 0], [1, 1]]):
        with pytest.raises(SwError):
            _crop_outline(wrong)


# ------------------------------------------------------------------------------------------ a whole sheet

A4 = (0.05, 0.15, 0.15, 0.2)  # what a view covers on the sheet, unless said otherwise


def test_a_note_on_the_title_block_is_found(paper):
    """The texts of the sheet format count for what lies on them; that they stand in the border, or on each other, does not."""
    fmt = lambda text, x, y: Note(text, x, y, owner=C.swAnnotationOwner_DrawingTemplate)
    zones = [fmt(str(i), 0.05 + 0.05 * i, 0.004) for i in range(4)]
    block = [fmt("DWG NO", 0.30, 0.03), fmt("TITLE", 0.30, 0.04), fmt("MATERIAL", 0.34, 0.031)]
    assert paper([View("V1", A4)], [*zones, *block, fmt("SHEET", 0.301, 0.041)])["ok"] is True
    r = paper([View("V1", A4)], [*zones, *block, Note("BREAK EDGES", 0.29, 0.042)])
    assert told(r) == ["text_overlap"] and "'TITLE' of the sheet format and note 'BREAK EDGES' lie on each other by 2.0 mm" == r["problems"][0]["what"]
    frame = Annotation("G", C.swGTol, (0.31, 0.031), ("25",))
    r = paper([View("V1", A4, [frame])], block)
    assert told(r) == ["text_overlap"] and "view_dimensions(view='V1', arrange=true)" in r["problems"][0]["fix"]


def test_a_scale_said_under_a_view_counts(paper):
    """A view at half the sheet's scale needs a text that says so: the sheet's own note does, within 20 mm of the view and nearer to it than to another."""
    small = lambda: View("V4", (0.3, 0.2, 0.36, 0.25), scale=0.5)
    r = paper([View("V1", A4), small()])
    assert told(r) == ["scale_not_shown"] and "SCALE 1:2" in r["problems"][0]["fix"]
    for x, y, enough in ((0.31, 0.19, True), (0.31, 0.177, True), (0.31, 0.17, False), (0.31, 0.26, True), (0.31, 0.22, True), (0.26, 0.19, False), (0.1, 0.14, False)):
        assert (paper([View("V1", A4), small()], [Note("ISOMETRIC VIEW FOR REFERENCE ONLY, NOT TO BE MEASURED, SCALE 1:2", x, y)])["ok"] is True) is enough, (x, y)
    below = View("V5", (0.3, 0.12, 0.36, 0.17))  # the note stands 4 mm over this one and 16 mm under the other
    assert told(paper([small(), below], [Note("SCALE 1:2", 0.31, 0.174)])) == ["scale_not_shown"]
    lettered = Note("SCALE 1:2", 0.31, 0.19, owner=C.swAnnotationOwner_DrawingTemplate)
    assert told(paper([small()], [lettered])) == ["scale_not_shown"]


def test_ok_is_open_when_something_was_not_checked(paper, tmp_path):
    """An assembly that is drawn is no fault; a model that is not loaded cannot be compared."""
    r = paper([View("V1", A4, model=Part("gearbox.sldasm", "assembly"))])
    assert r["ok"] is True and not r["not_checked"] and "not for gearbox.sldasm" in r["note"]
    (tmp_path / "far.sldprt").touch()
    away = View("V1", A4)
    away.GetReferencedModelName = lambda: str(tmp_path / "far.sldprt")
    r = paper([away])
    assert r["ok"] is None and r["not_checked"] == ["dimensions of far.sldprt: it is not loaded; open_document loads it"]
    r = paper([away], [Note("A", 0.2, 0.2), Note("B", 0.201, 0.201)])
    assert r["ok"] is False and r["not_checked"]


def test_a_broken_view_whose_edges_are_those_of_the_whole_part(paper):
    """A bar of 1000 mm at 1:2, broken to 170 mm on the sheet. Its position stays; whichever edges SolidWorks tells, the bar is where it is drawn."""
    drawn, short = (0.125, 0.20, 0.295, 0.22), (0.12, 0.195, 0.30, 0.225)

    def bar(box, *annotations, outline=short):
        v = View("Bar", box, annotations, scale=0.5)
        v.Position, v.GetOutline = (0.21, 0.21), lambda: outline
        return v

    for box, whole in ((drawn, False), ((-0.04, 0.20, 0.46, 0.22), True)):
        r = paper([bar(box)], scale=(1, 2))
        assert r["ok"] is True and ("Texts on edges of the part are not found in Bar" in r["note"]) is whole
        assert tc.drawn_box(bar(box)) == pytest.approx(drawn)
        r = paper([bar(box, Annotation("G", C.swGTol, (0.2, 0.198), ("25",)))], scale=(1, 2))
        assert told(r) == ([] if whole else ["line_through_text"]) and r["ok"] is whole  # said in the note
    upright = bar((0.20, 0.0, 0.22, 0.42), outline=(0.195, 0.12, 0.225, 0.30))
    assert tc.drawn_box(upright) == pytest.approx((0.20, 0.125, 0.22, 0.295))
    assert tc.drawn_box(bar((0.0, 0.0, 0.42, 0.42))) == short  # broken both ways: the air is not known
    moved = bar(drawn)
    moved.Position = (0.25, 0.21)  # the edges of a view that stands 40 mm further left
    moved.GetPolylines7 = lambda option, _: bar(drawn).GetPolylines7(option, _)
    assert tc.drawn_box(moved) == pytest.approx(drawn)


def test_what_draws_nothing_does_not_stop_the_checks(paper):
    """A symbol of arcs alone has no text or line to measure; the texts on each other are found all the same."""
    dot = Annotation("Dowel1", C.swDowelSym, (0.1, 0.18))
    r = paper([View("V1", A4, [dot, Dimension("D9@S", 0.01, text="")])], [Note("FIRST", 0.1, 0.25), Note("SECOND", 0.105, 0.251)])
    assert told(r) == ["text_overlap"] and not r["not_checked"]
    dot.dangling = True
    assert paper([View("V1", A4, [dot])])["problems"][0]["at"] == [100.0, 180.0]


def test_a_second_position_is_part_of_its_view(paper):
    """An alternate position lies over the view it belongs to; what it covers of another view is told, with the view to move."""
    slide = Part("slide.sldasm", "assembly")
    owner, out = View("V1", A4, scale=0.5, model=slide), View("V5", (0.05, 0.15, 0.21, 0.2), scale=0.5, model=slide, kind=C.swDrawingAlternatePositionView)
    said = Note("SCALE 1:2", 0.06, 0.14)
    assert paper([owner, out], [said])["ok"] is True
    other = View("V2", (0.2, 0.15, 0.3, 0.2))
    r = paper([owner, other, out], [said])
    assert told(r) == ["views_overlap"] and "V5 and V2" in r["problems"][0]["what"] and "edit_view(view='V1'" in r["problems"][0]["fix"]
    drw = Drawing([owner, other, out])
    assert [td._in_the_way(v, drw) for v in (owner, out, other)] == [[], ["V2"], ["V5"]]
    out.ModelToViewTransform = other.ModelToViewTransform
    assert td._picture_of(out, [owner, out]) == "V5"  # another place, and no view it was made from
    out.base = owner
    assert td._picture_of(out, [owner, out]) == "V1"


def test_the_answer_for_a_second_position(paper, monkeypatch):
    """edit_view names the view SolidWorks makes for it, not as one that changed or that lies on the other; what it reaches over is told."""
    slide = Part("slide.sldasm", "assembly")
    owner, right = View("V1", A4, model=slide), View("V2", (0.2, 0.15, 0.3, 0.2), model=slide)
    owner.IsExploded, owner.GetDisplayTangentEdges2 = lambda: False, lambda: 0
    drw = Drawing([owner, right])
    drw.ForceRebuild3 = lambda top: True

    def show(reach):
        right.next = View("V5", (0.05, 0.15, reach, 0.2), model=slide, kind=C.swDrawingAlternatePositionView)
        return right.next

    monkeypatch.setattr(SW, "active", lambda kind=None: drw)
    monkeypatch.setattr(td, "_view_facts", lambda view: {})
    monkeypatch.setattr(td, "_other_position", lambda view, wanted, configuration: wanted)
    for reach, over in ((0.16, None), (0.22, ["V2"])):
        right.next = None
        monkeypatch.setattr(td, "_show_position", lambda doc, view, configuration, reach=reach: show(reach))
        r = td.edit_view(**{**{n: None if p.default is inspect.Parameter.empty else p.default for n, p in inspect.signature(td.edit_view).parameters.items()}, "view": "V1", "alternate_position": "Out"})
        assert r["alternate_position"] == {"configuration": "Out", "view": "V5"} and "also_changed" not in r and r.get("overlaps") == over


def test_dimensions_given_on_the_drawing(paper, monkeypatch):
    """A reference dimension or a size in a hole callout stands for one dimension of the model with the same value and of the same kind."""
    radius = Dimension("D4@S", 0.005, "swRadialDimension")
    radius.Diametric = False
    part = Part(features=[("Sketch1", [Dimension("D1@S", 0.05), Dimension("D2@S", 0.05, tolerance=7), Dimension("D3@S", 0.01, "swDiameterDimension"), radius], ())])
    ref = lambda name, value, kind="swLinearDimension", **k: Dimension(f"{name}@V1@Draw1.Drawing", value, kind, text="", **k)
    sheet = lambda *dims: paper([View("V1", A4, dims, model=part)])
    r = sheet()
    assert told(r) == ["missing_dimension"] and r["problems"][0]["what"].startswith("4 dimensions of p.sldprt")
    r = sheet(ref("RD1", 0.05), ref("RD2", 0.02), ref("RD3", 0.01, "swRadialDimension"))
    assert [(x["dimension"], x["given_by"]) for x in r["by_reference"]] == [("D1@S@p.Part", "RD1@V1@Draw1.Drawing"), ("D3@S@p.Part", "RD3@V1@Draw1.Drawing")]
    assert r["problems"][0]["what"].endswith("D2@S@p.Part, D4@S@p.Part")  # 50 is given once and wanted twice
    r = sheet(ref("RD1", 0.05), ref("RD2", 0.05), ref("RD3", 0.01, "swRadialDimension"), ref("RD4", 0.01, "swRadialDimension"))
    assert told(r) == ["tolerance_missing"] and "D2@S@p.Part has a tolerance in the model" in r["problems"][0]["what"]
    r = sheet(ref("RD1", 0.05), ref("RD2", 0.05, tolerance=7), ref("RD3", 0.01, "swRadialDimension"), ref("RD4", 0.01, "swRadialDimension"))
    assert r["ok"] is True and {x["dimension"]: x["given_by"] for x in r["by_reference"]}["D2@S@p.Part"].startswith("RD2")
    size = lambda name, value, kind: SimpleNamespace(name=name, value=value, angle=False, tolerance=lambda: (kind,))
    monkeypatch.setattr(tc.callout, "sizes", lambda dd: dd.sizes)
    r = sheet(ref("RD5", 0.01, "swDiameterDimension", sizes=[size("thru hole diameter", 0.01, C.swTolNONE), size("counterbore depth", 0.05, 7)]))
    assert [x["given_by"].split(" in ")[0] for x in r["by_reference"]] == ["the counterbore depth", "the thru hole diameter"]
    # the callout of a hole that was cut has its diameter as value, and its depth in the text; with a chamfer the hole is text above that
    monkeypatch.setattr(tc.td, "_written_in", lambda doc, dd, angular: (1.0, "mm"))
    for value, texts in ((0.01, {C.swDimensionTextCalloutAbove: "", C.swDimensionTextSuffix: "<HOLE-DEPTH>50.00 TYP"}),
                         (0.0114, {C.swDimensionTextCalloutAbove: "4X <MOD-DIAM>10.00<HOLE-DEPTH>50.00", C.swDimensionTextSuffix: " X 90°"})):
        cut = ref("RD5", value, "swDiameterDimension", sizes=[])
        cut.ShowDimensionValue, cut.GetText = True, texts.get
        r = sheet(cut)
        assert [(x["dimension"], x["given_by"]) for x in r["by_reference"]] == [("D1@S@p.Part", "RD5@V1@Draw1.Drawing"), ("D3@S@p.Part", "RD5@V1@Draw1.Drawing")]
        assert not r.get("not_checked")
    monkeypatch.setattr(tc.callout, "sizes", lambda dd: 1 / 0)
    assert sheet(ref("RD5", 0.01, sizes=[]))["not_checked"][-1].startswith("the sizes in the hole callout RD5")


def test_sizes_that_are_text_in_a_hole_callout(paper, monkeypatch):
    """The callout of a hole that was cut has one size as its value. The others are text: rounded, and nothing a tolerance can go on."""
    inch, unit = 0.0254, [(1.0, "mm")]
    monkeypatch.setattr(td, "_written_in", lambda doc, dd, angular: unit[0])
    monkeypatch.setattr(tc.callout, "sizes", lambda dd: dd.sizes)
    ref = lambda name, value, **k: Dimension(f"{name}@V1@Draw1.Drawing", value, text="", **k)

    def told_of(marked, texts, value, *more):
        cut = ref("RD5", value, kind="swDiameterDimension", sizes=[])
        cut.ShowDimensionValue, cut.GetText = True, dict(zip((C.swDimensionTextPrefix, C.swDimensionTextCalloutAbove, C.swDimensionTextSuffix), texts)).get
        return paper([View("V1", A4, [cut, *more], model=Part(features=[("Cut", marked, ())]))])

    depth, bore, sink = (Dimension(f"{n}@Cut", value, kind, tolerance=7) for n, value, kind in (("Depth", 0.02, "swLinearDimension"), ("Bore", 0.01, "swDiameterDimension"), ("Sink", 0.0114, "swDiameterDimension")))
    plain = ("<MOD-DIAM>", "", "<HOLE-DEPTH>20.00"), 0.01
    chamfered = ("<HOLE-SINK><MOD-DIAM>", "4X <MOD-DIAM>10.00<HOLE-DEPTH>20.00", " X 90°"), 0.0114
    for marked, callout, remedy in ((depth, plain, "section_view"), (depth, chamfered, "section_view"), (bore, chamfered, "the round edge of the bore], kind='auto'")):
        r = told_of([marked], *callout)
        assert told(r) == ["tolerance_missing"] and remedy in r["problems"][0]["fix"] and "RD5" not in r["problems"][0]["fix"]  # there it would go on another size
        assert r["problems"][0]["what"] == f"{marked.name}@p.Part has a tolerance in the model, and RD5@V1@Draw1.Drawing gives this size as text, which takes none"
        assert told_of([marked], *callout, ref("RD6", marked.value, tolerance=7, kind="swLinearDimension" if marked is depth else "swDiameterDimension"))["ok"] is True
    assert told_of([bore], *plain)["problems"][0]["fix"].startswith("view_dimensions(view='V1', tolerance={'RD5@V1@Draw1.Drawing': {type, plus, minus}})")
    assert "{type, plus, minus, of: 'countersink diameter'}" in told_of([sink], *chamfered)["problems"][0]["fix"]

    unit[0] = 25.4, "in"
    depths = lambda *values: [Dimension(f"D{i}@Cut", v * inch) for i, v in enumerate(values)]
    given = ("<MOD-DIAM>", "", "<HOLE-DEPTH>.313"), 0.5 * inch
    assert told_of(depths(0.3125), *given)["ok"] is True  # 5/16 with three decimals
    assert told_of([Dimension("Bore@Cut", 0.4375 * inch, "swDiameterDimension")], ("<HOLE-SINK><MOD-DIAM>", "<MOD-DIAM>.438 THRU", " X 90°"), 0.5 * inch)["ok"] is True
    assert told(told_of(depths(0.312), *given)) == ["missing_dimension"]
    assert told(told_of(depths(1.02), ("<MOD-DIAM>", "", "<HOLE-DEPTH>1"), 0.5 * inch)) == ["missing_dimension"]  # 1.00 in a document without the zeros
    r = told_of(depths(0.3125, 0.313), *given)  # one text stands for one of them
    assert told(r) == ["missing_dimension"] and r["problems"][0]["what"].startswith("1 dimensions")
    r = told_of(depths(0.3125, 0.313), *given, ref("RD6", 0.3125 * inch))
    assert r["ok"] is True and [x["given_by"][:3] for x in r["by_reference"]] == ["RD6", "RD5"]  # the nearest


def test_dimensions_of_the_configuration_drawn(paper):
    """A plate whose hole is in configuration -2 only: whether its diameter is wanted follows from what is drawn, not from what is active."""
    def hole(active):
        sketch = Feature("Sketch2", [Dimension("D1@H", 0.01, "swDiameterDimension")], active=active, kind="ProfileFeature")  # stands before the cut it is in
        return Part(features=[("Sketch1", [Dimension("D1@S", {"-1": 0.05, "-2": 0.06})], ()), sketch, Feature("Hole", [], ("-1",), active, [sketch])], active=active)

    given = Dimension("RD1@V1@Draw1.Drawing", 0.06, text="")
    for active in ("-1", "-2"):
        for shown, wanted in (("-1", ["D1@S"]), ("-2", ["D1@H"])):  # 60 mm is the length in -2
            r = paper([View("V1", A4, [given], model=hole(active), configuration=shown)])
            assert r["problems"][0]["what"].split(": ")[1] == ", ".join(f"{n}@p.Part" for n in wanted), (active, shown)
        both = [View("V1", A4, model=(model := hole(active)), configuration="-1"), View("V2", (0.2, 0.15, 0.3, 0.2), model=model, configuration="-2")]
        assert paper(both)["problems"][0]["what"].startswith("2 dimensions")
        for order in (["-1", "-2"], ["-2", "-1"]):  # as the views come, and SolidWorks answers in an order of its own
            assert {n.partition("@p.")[0]: m.shown_in for n, m in tc._marked_dimensions(hole(active), order).items()} == {"D1@S": order, "D1@H": ["-2"]}
    assert paper([View("V1", A4, model=Part(features=[("Mirror1", [], ("-1",))], active="-1"), configuration="-2")])["ok"] is True  # it has no dimensions, suppressed or not


def test_the_number_of_a_pattern_is_no_missing_dimension(paper):
    part = Part(features=[("LPattern1", [Dimension("D1@LPattern1", 3, "swDimensionParamTypeInteger"), Dimension("D3@LPattern1", 0.03)], ())])
    assert paper([View("V1", A4, model=part)])["problems"][0]["what"].endswith("1 dimensions of p.sldprt that are marked for the drawing are on none of its sheets: D3@LPattern1@p.Part")


def test_the_sizes_of_a_wizard_hole_are_in_its_callout(paper, monkeypatch):
    """The wizard marks every size of its profile for the drawing, a diameter as the length it is there. The callout of the hole gives
    them, also from a copy in a pattern or in a mirror image of the pattern; where the holes are, it does not say."""
    size = lambda name, value, kind=0: SimpleNamespace(name=name, value=value, angle=False, tolerance=lambda: (kind or C.swTolNONE,))
    monkeypatch.setattr(tc.callout, "sizes", lambda dd: dd.sizes)
    monkeypatch.setattr(td, "_beside", lambda edge: [SimpleNamespace(GetFeature=lambda f=f: f) for f in edge])

    def told_of(on=None, bore=0, tolerance=0, sizes=None, depth=0, section=(), more=()):
        places = Feature("Sketch3", [Dimension("D1@Sketch3", 0.02)], kind="ProfileFeature")
        profile = Feature("Sketch2", [Dimension("Dia@Sketch2", 0.0055, tolerance=tolerance), Dimension("Depth@Sketch2", 0.02, tolerance=depth), Dimension("Angle@Sketch2", 2.06, "swAngularDimension")], kind="ProfileFeature")
        block = Feature("Boss", kind="Extrusion")
        hole = Feature("CBORE1", sketches=[places, profile], kind="HoleWzd", parents=[block])
        copies = Feature("LPattern1", kind="LPattern", parents=[hole, block])
        mirrored = Feature("Mirror1", kind="MirrorPattern", parents=[copies])
        shown = [Dimension("D1@Sketch3", 0.02)]
        if on is not None:
            shown.append(d := Dimension("RD1@V1@Draw1.Drawing", 0.0055, "swDiameterDimension", sizes=[size("thru hole diameter", 0.0055, bore)] if sizes is None else sizes, text=""))
            d.annotation.GetAttachedEntities3 = lambda: [[block, {"hole": hole, "copy": copies, "mirror": mirrored, "other": block}[on]]]
        part = Part(features=[block, hole, copies, mirrored, Feature("Rib", more)])
        return paper([View("V1", A4, shown, model=part), *([View("Section", (0.25, 0.15, 0.35, 0.2), section, model=part)] if section else [])])

    r = told_of()
    assert told(r) == ["missing_dimension"] and "no callout gives the sizes of the hole CBORE1 of p.sldprt: Dia@Sketch2" in r["problems"][0]["what"] and "hole_callout" in r["problems"][0]["fix"]
    for on in ("hole", "copy", "mirror"):
        r = told_of(on)
        assert r["ok"] is True and [x["given_by"] for x in r["by_reference"]] == ["the thru hole diameter in the hole callout RD1@V1@Draw1.Drawing", *["the hole callout RD1@V1@Draw1.Drawing"] * 2]
    assert told(told_of("other")) == ["missing_dimension"]  # a callout of another hole
    r = told_of("hole", tolerance=7)
    assert told(r) == ["tolerance_missing"] and "of: 'thru hole diameter'" in r["problems"][0]["fix"] and told_of("hole", bore=7, tolerance=7)["ok"] is True
    own = lambda tolerance: Dimension("RD2@Section@Draw1.Drawing", 0.02, tolerance=tolerance, text="")
    for section in ((), [own(0)]):  # a tolerance on the depth, which this callout does not write: on the bore it would be wrong
        r = told_of("hole", depth=7, section=section)
        assert told(r) == ["tolerance_missing"] and r["problems"][0]["what"] == "Depth@Sketch2@p.Part has a tolerance in the model, and the hole callout RD1@V1@Draw1.Drawing does not write this size"
        assert "section_view" in r["problems"][0]["fix"] and "RD1" not in r["problems"][0]["fix"]
    r = told_of("hole", depth=7, section=[own(7)])
    assert r["ok"] is True and {x["dimension"]: x["given_by"] for x in r["by_reference"]}["Depth@Sketch2@p.Part"] == "RD2@Section@Draw1.Drawing"
    rib = [Dimension("D9@Rib", 0.02, tolerance=7)]
    assert told_of("hole", section=[own(7)], more=rib)["ok"] is True  # a depth without one leaves the dimension to the rib
    assert told(told_of("hole", depth=7, section=[own(7)], more=rib)) == ["missing_dimension"]  # one dimension stands for one of the two


def test_a_fit_with_the_limits_of_another_size_is_found(paper, monkeypatch):
    """The limits of a fit are numbers in a hole callout: after the hole went from 5.5 to 11 mm they are not those of H7 any more."""
    monkeypatch.setattr(tc.callout, "sizes", lambda dd: dd.sizes)

    def told_of(value, shaft=""):
        size = SimpleNamespace(name="thru hole diameter", value=value, angle=False, tolerance=lambda: (C.swTolFITWITHTOL, 0.0, 0.000012, "H7", shaft))
        return paper([View("V1", A4, [Dimension("RD1@V1", value, "swDiameterDimension", sizes=[size], at=(0.1, 0.22), text="")])])

    assert told_of(0.0055)["ok"] is True
    assert told_of(0.011, shaft="g6")["ok"] is True  # with two classes the sheet has none
    r = told_of(0.011)
    assert told(r) == ["tolerance_outdated"] and r["problems"][0]["at"] == [100.0, 220.0]
    assert r["problems"][0]["what"] == "the thru hole diameter in the hole callout RD1@V1 has the limits +0.012/0 for H7, which are +0.018/0 at 11 mm"
    assert "{'RD1@V1': {type: 'fit_with_tolerance', hole: 'H7', of: 'thru hole diameter'}}" in r["problems"][0]["fix"]


def test_the_fix_fits_what_lies_there(paper):
    """view_dimensions moves dimensions and frames; it knows nothing of two notes or weld symbols of a view."""
    fix = lambda *a, **k: paper([View("V1", A4, a)], **k)["problems"][0]["fix"]
    size = Dimension("D1@S", 0.05, at=(0.2, 0.25))
    frame, weld, other = (Annotation(n, k, (0.201, 0.251), ("25",)) for n, k in (("G", C.swGTol), ("W", C.swWeldSymbol), ("X", C.swWeldSymbol)))
    notes = [Note("MASK DURING ANODIZE", 0.2, 0.25), Note("BREAK EDGE", 0.205, 0.251)]
    assert "arrange=true), or move={name: [x, y]}" in fix(size, weld) and "move={" not in fix(frame, weld) and "arrange=true" in fix(frame, notes[0])
    for pair in (notes, (weld, other), (weld, notes[0])):
        assert "view_dimensions" not in fix(*pair) and "add it again" in fix(*pair)
    off = Note("OFF THE SHEET", -0.02, 0.1)
    assert "arrange=true" in fix(off) and "arrange" not in fix(Annotation("W", C.swWeldSymbol, (-0.02, 0.1), ("25",)))


# ------------------------------------------------------------------------------------------ labels that are moved

@pytest.fixture
def tidy(paper, monkeypatch):
    """tidy(views, ...) runs the tidy step of view_dimensions(arrange=true) and gives its answer and the places of the dimensions."""
    monkeypatch.setattr(td, "_drawing_area", lambda drw: (0.02, 0.02, 0.40, 0.28))

    def run(*views, **how):
        r = td._tidy_annotations(drw := Drawing(list(views)), drw, **how)
        return r, {a.name: tuple(round(c * 1000, 1) for c in a.pos) for v in views for a in v.annotations}

    return run


PLATE = (0.105, 0.105, 0.215, 0.175)


def test_a_label_that_stands_well_stays(tidy):
    """Placed by hand, over the view and far beside it, with nothing near: neither goes to a column, nor a label of another view."""
    labels = [diameter("D1@S", (0.205, 0.15), (0.21, 0.19)), diameter("D2@S", (0.19, 0.115), (0.25, 0.205)), upright_dimension("D3@S", 0.232, 0.105, 0.175)]
    r, places = tidy(View("V1", PLATE, labels), view="V1")
    assert r["moved"] == 0 and r["clear"] and places["D1@S"] == (210, 190) and places["D2@S"] == (250, 205)
    on_it = diameter("D1@T", (0.15, 0.24), (0.15, 0.235))
    r, places = tidy(View("V1", PLATE), View("V2", (0.105, 0.21, 0.215, 0.26), [on_it]), view="V1")
    assert r["moved"] == 0 and places["D1@T"] == (150, 235)
    assert tidy(View("V1", PLATE), View("V2", (0.105, 0.21, 0.215, 0.26), [on_it]), view="V2")[0]["moved"] == 1


def test_labels_keep_off_the_side_with_a_dimension(tidy):
    """Two diameters on the view go to the left of it when their leaders would cross a vertical dimension on the right, and stay there."""
    labels = [diameter("D1@S", (0.205, 0.165), (0.15, 0.16)), diameter("D2@S", (0.19, 0.115), (0.195, 0.12)), upright_dimension("D3@S", 0.232, 0.105, 0.175)]
    view = View("V1", PLATE, labels)
    r, places = tidy(view, view="V1")
    assert (r["moved"], r["clear"], r["crossings"]) == (2, True, []) and places["D1@S"][0] < 90 and places["D2@S"][0] < 90 and places["D1@S"][1] > places["D2@S"][1]
    assert tidy(view, view="V1") == ({**r, "moved": 0}, places)
    beside = lambda low, high: View("V1", PLATE, [diameter("D1@S", (0.205, 0.165), (0.15, 0.16)), upright_dimension("D3@S", 0.232, low, high), upright_dimension("D4@S", 0.097, low, high)])
    r, places = tidy(view := beside(0.105, 0.175), view="V1")  # one on either side: the leader goes round the upper end of the nearer one
    assert (r["moved"], r["clear"], r["crossings"]) == (1, True, []) and places["D1@S"][0] > 232 and places["D1@S"][1] > 175
    assert tidy(view, view="V1")[0]["moved"] == 0
    r, places = tidy(view := beside(0.02, 0.28), view="V1")  # from edge to edge of the drawing area: off the view, and the crossing is told
    assert r["moved"] == 1 and r["clear"] and r["crossings"] == [["D1@S", "D3@S"]]
    assert tidy(view, view="V1")[0]["moved"] == 0


@pytest.mark.parametrize("along", [False, True], ids=["level", "along the leader"])
def test_leaders_rather_cross_dimension_lines_than_each_other(tidy, along):
    """Seven holes with the rows of their places on one side and the width on the other: no leader gets by without crossing one of
    them, and none goes round them all across the sheet, through the view below. ISO writes a text along its leader, which is
    steep before the texts stand beside the view: the room they take is that of texts that are nearly level."""
    box = (0.06, 0.17, 0.18, 0.25)
    at = lambda x, y: (0.12 + x / 1000, 0.21 + y / 1000)
    circles = [(-45, -25), (-45, 10), (-20, 30), (10, -10), (40, 25), (45, -30), (30, -5)]
    labels = [diameter(f"D{i}@S", at(x, y), at(x + 2, y + 3)) for i, (x, y) in enumerate(circles)]
    for d, (fx, fy) in zip(labels, (at(*c) for c in circles)) if along else ():
        d.annotation.texts, d.annotation.angle = ("Ø18.00",), lambda x, y, fx=fx, fy=fy: math.atan((y - fy) / (x - fx))
    places = [upright_dimension(f"D{n + 10}@S", 0.188 + 0.008 * n, *sorted((0.21, 0.21 + y / 1000))) for n, y in enumerate((-5, 10, -10, 25, -25, 30, -30))]
    view = View("V1", box, [*labels, *places, upright_dimension("W@S", 0.052, 0.17, 0.25)])
    r, spots = tidy(view, View("V2", (0.06, 0.09, 0.18, 0.11)), view="V1")
    names = {d.name for d in labels}
    assert r["clear"] and r["moved"] == 7 and not [pair for pair in r["crossings"] if set(pair) <= names], r
    heights = {side: [spots[f"D{i}@S"][1] for i in sorted(range(7), key=lambda i: circles[i][1]) if (spots[f"D{i}@S"][0] > 120) is side] for side in (True, False)}
    assert all(h == sorted(h) and 165 < min(h, default=200) and max(h, default=200) < 250 for h in heights.values()), spots
    assert tidy(view, View("V2", (0.06, 0.09, 0.18, 0.11)), view="V1")[0]["moved"] == 0


def test_a_text_without_room_is_named(tidy, paper, monkeypatch):
    """Two diameters lie on a view that fills the drawing area: arranging says which texts stayed there."""
    monkeypatch.setattr(td, "_drawing_area", lambda drw: (0.10, 0.10, 0.22, 0.18))
    labels = [diameter("D1@S", (0.15, 0.14), (0.15, 0.15)), diameter("D2@S", (0.17, 0.12), (0.17, 0.13))]
    r, _ = tidy(view := View("V1", PLATE, labels), view="V1")
    assert (r["moved"], r["clear"], r["no_room"]) == (0, False, ["D1@S", "D2@S"])
    drw = Drawing([view])
    drw.Extension = SimpleNamespace(GetUserPreferenceInteger=lambda pref, option: 2)
    monkeypatch.setattr(SW, "active", lambda kind=None: drw)
    monkeypatch.setattr(SW, "rebuild", lambda doc: True)
    monkeypatch.setattr(td, "_dimension_tolerance", lambda tol: (C.swTolNONE, 0.0, 0.0, "", ""))
    monkeypatch.setattr(Dimension, "GetPrimaryPrecision2", lambda s: 2, raising=False)
    said = td.view_dimensions("V1", arrange=True)["warning"]
    assert said.startswith("There is no free place for D1@S, D2@S: ") and td._without_room(r, ["D1@S"]).startswith("There is no free place for D2@S: ")
    assert td._without_room({"clear": True}) == td._without_room(None) == ""


def test_a_full_side_hands_nothing_over_onto_another_view(tidy):
    """Four widths above a view that has room for one row there. Those of the view below stand where the others would go."""
    top, front = (0.10, 0.20, 0.20, 0.26), (0.10, 0.10, 0.20, 0.15)  # their outlines end 5 mm further out
    width = lambda name, i, y, foot: level_dimension(f"{name}{i}@S", y, 0.10, 0.12 + 0.02 * i, foot)

    def arranged(*theirs):
        mine = [width("D", i, 0.27 + 0.001 * i, 0.26) for i in range(1, 5)]
        view = View("Top", top, mine, orientation="*Top")
        drw = Drawing([view, View("Front", front, theirs)])
        at, off, _ = td._arrange(drw, drw, view, [(d.name, d, d) for d in mine], 0.008)
        assert not td._on_other_views(drw, "Top", at)
        return {n[:2]: round(y * 1000) for n, (_, y) in at.items()}, [n[:2] for n in off]

    assert arranged() == ({"D1": 273, "D2": 187, "D3": 179, "D4": 171}, [])
    stay = {"D1": 273, "D2": 281, "D3": 289, "D4": 297}, ["D2", "D3", "D4"]
    assert arranged(*(width("F", i, 0.155 + 0.008 * i, 0.15) for i in range(1, 5))) == stay
    assert arranged(width("F", 4, 0.193, 0.15)) == stay  # its text reaches into the air round the other view


def test_a_row_that_meets_another_view_is_named(tidy, paper, monkeypatch):
    """The width of the lower view goes above it, where one of the upper view stands that was not arranged yet."""
    lower = View("Front", (0.10, 0.10, 0.20, 0.15), [level_dimension("F1@S", 0.17, 0.10, 0.18, 0.15)])
    drw = Drawing([lower, View("Top", (0.10, 0.20, 0.20, 0.26), [level_dimension("D1@S", 0.162, 0.10, 0.18, 0.2)], orientation="*Top")])
    drw.Extension = SimpleNamespace(GetUserPreferenceInteger=lambda pref, option: 2)
    monkeypatch.setattr(SW, "active", lambda kind=None: drw)
    monkeypatch.setattr(SW, "rebuild", lambda doc: True)
    monkeypatch.setattr(td, "_dimension_tolerance", lambda tol: (C.swTolNONE, 0.0, 0.0, "", ""))
    monkeypatch.setattr(Dimension, "GetPrimaryPrecision2", lambda s: 2, raising=False)
    said = td.view_dimensions("Front", arrange=True)["warning"]
    assert said == "F1@S meets D1@S of Top: arrange that view as well, make room between the two with edit_view, or move one of them."
    drw.views[1].dims[0].annotation.pos = (0.14, 0.18)
    assert "warning" not in td.view_dimensions("Front", arrange=True)


def test_only_the_label_in_trouble_moves(tidy):
    """One of three lies on the view: it takes the free height beside the two others; on a new drawing all three get in line."""
    three = lambda: View("V1", PLATE, [diameter("D1@S", (0.2, 0.165), (0.15, 0.16)), diameter("D2@S", (0.2, 0.12), (0.24, 0.12)), diameter("D3@S", (0.2, 0.15), (0.24, 0.15))])
    r, places = tidy(three(), view="V1")
    assert r["moved"] == 1 and r["crossings"] == [] and places["D2@S"] == (240, 120) and places["D3@S"] == (240, 150) and places["D1@S"][0] == 230
    r, places = tidy(three(), hide_copies=True)
    assert r["moved"] == 3 and {x for x, _ in places.values()} == {230}
    r, places = tidy(three(), only={"D2@S"})  # as after a parts list: its balloons, and nothing else
    assert r["moved"] == 0 and places["D1@S"] == (150, 160)


def test_labels_go_round_lines_that_stay():
    outline, area = (0.0, 0.0, 0.1, 0.04), (-0.05, -0.05, 0.2, 0.09)
    item = ("a", (0.09, 0.02), 0.02, 0.004)
    wall = [((0.105, 0.0), (0.105, 0.04))]
    assert shapes.place_labels([item], outline, area, [], lines=[])["a"][0] == pytest.approx(0.11)
    assert shapes.place_labels([item], outline, area, [], lines=wall)["a"][0] == pytest.approx(-0.03)
    both = [((x, -0.01), (x, 0.03)) for x in (0.105, -0.005)]  # past the upper end of the one on the right by the height of the text
    (x, y) = shapes.place_labels([item], outline, area, [], lines=both)["a"]
    assert x == pytest.approx(0.11) and (y + 0.002 - 0.02) / 0.02 * 0.015 + 0.02 == pytest.approx(0.034)
    held = [(0.105, 0.0, 0.15, 0.015), (0.105, 0.025, 0.15, 0.04)]  # a gap of 10 mm between two texts on the right, where a column has no room
    assert shapes.place_labels([item], outline, area, held, lines=[])["a"] == pytest.approx((0.11, 0.018))


def test_a_text_far_beyond_its_extension_lines_comes_back(paper):
    """SolidWorks writes the dimensions of a sketch it dimensioned by itself in a row beside the part."""
    def row(size, x, high=False):  # the text round x is 10.5 mm wide
        ends = [(0.1, 0.2), (0.1 + size, 0.2)]
        ends, at = ([(b, a) for a, b in ends], (0.2, x)) if high else (ends, (x, 0.2))
        return td._along(Annotation("a", C.swDisplayDimension, at, ("80.00",), heads=[(p, (1, 0)) for p in ends]), high)

    for given, to, span in (((0.045, 0.3), 0.1225, (0.1, 0.145)), ((0.045, 0.13), 0.13, (0.1, 0.145)), ((0.01, 0.3), 0.12025, (0.1, 0.1255)),
                            ((0.01, 0.05), 0.08975, (0.0845, 0.11)), ((0.01, 0.112), 0.112, (0.1, 0.11725)), ((0.045, 0.3, True), 0.1225, (0.1, 0.145))):
        size, where, (low, high) = row(*given)
        assert (size, where, low, high) == pytest.approx((given[0], to, *span)), given
    assert td._along(Annotation("a", C.swDisplayDimension, (0.3, 0.2), ("80.00",)), False) is None  # no arrows drawn


# ------------------------------------------------------------------------------------------ weld symbols

class Weld(Annotation):
    """A weld symbol as SolidWorks keeps it, its texts by (above the line, which). It takes any name for the symbol of a weld and
    draws it for a tag."""

    def __init__(self, knows=("<WELD-", "<AWLD-")):
        super().__init__("W1", C.swWeldSymbol, (0.1, 0.1))
        self.legs, self.knows = [(0.12, 0.1, 0, 0.11, 0.12, 0, 0.11, 0.12, 0)], knows
        self.sides, self.dashed, self.round, self.flag, self.process = {}, 0, False, C.swFieldWeldNone, ""

    GetAnnotation = lambda s: s
    GetSymmetric = lambda s: s.dashed
    GetPeripheral = lambda s: s.round
    GetFieldWeld = lambda s: s.flag

    def SetText(self, above, left, symbol, right, stagger, contour):
        self.sides[above] = left, symbol, right
        self.texts = [t for left, symbol, right in self.sides.values() for t in (left, right, symbol if symbol.startswith(self.knows) else "") if t]
        return True

    def SetSymmetric(self, how):
        self.dashed = how

    def SetPeripheral(self, on):
        self.round = on

    def SetFieldWeld(self, flag):
        self.flag = flag

    def SetProcess(self, on, text, reference):
        self.process = text

    def GetText(self, which):
        at = {getattr(C, f"swWeld{n}Text{'Above' if above else 'Below'}"): (above, i) for above in (True, False) for i, n in enumerate(("Left", "Symbol", "Right"))}
        return self.process if which == C.swWeldProcessText else self.sides.get(at[which][0], ("", "", ""))[at[which][1]]


@pytest.fixture
def weld(paper, monkeypatch):
    """weld(symbol, standard of the weld symbols, overall standard, ...) runs add_weld_symbol with that symbol for SolidWorks' new one."""
    C.update({f"swDetailingStandard{n}": i for i, n in enumerate(("ANSI", "ISO", "DIN", "JIS", "BS", "GOST", "GB", "UserDefined"), 1)}, swDetailingNoOptionSpecified=0)
    monkeypatch.setattr(td, "_pointed_at", lambda *a: contextlib.nullcontext())
    monkeypatch.setattr(td, "_delete", lambda doc, *things: None)
    monkeypatch.setattr(SolidWorks, "app", SimpleNamespace(IsSame=lambda a, b: int(a is b)))
    defaults = {n: p.default for n, p in inspect.signature(td.add_weld_symbol).parameters.items()}

    def run(symbol, own, overall, **given):
        drw = Drawing([view := View("V1", (0.1, 0.1, 0.2, 0.2))])
        drw.Extension = SimpleNamespace(GetUserPreferenceInteger=lambda pref, option: own if option == C.swDetailingWeldSymbol else overall)
        drw.InsertWeldSymbol3 = lambda: view.annotations.append(symbol) or symbol
        monkeypatch.setattr(SW, "active", lambda kind=None: drw)
        return td.add_weld_symbol(**{**defaults, "view": "V1", "edge": "edge@0,0,0", "position": [50, 50], **given})

    return run


ISO, ASME = 2, 1


def test_weld_symbols_follow_their_own_standard(weld):
    """The arrow side stands above the line in ISO and below it in ASME; which one it is, the weld symbol section says, not the overall standard."""
    r = weld(w := Weld(), ASME, ISO, size="6")
    assert r["standard"] == "ASME" and w.sides == {False: ("6", "<AWLD-FILL>", "")} and w.dashed == 0
    r = weld(w := Weld(), ISO, ASME, size="z5", side="other")
    assert r["standard"] == "ISO" and r["other_side"] == "z5 fillet" and w.sides == {False: ("z5", "<WELD-FILL>", "")} and w.dashed == C.swWeldDashedLineOnBottom
    weld(w := Weld(), ASME, ASME, size="6", side="other")
    assert w.sides == {True: ("6", "<AWLD-FILL>", "")}
    assert weld(Weld(), 0, ISO, size="z5")["standard"] == "ISO"  # no answer for the section: the overall one
    with pytest.raises(SwError, match="Annotations > Weld Symbols"):
        weld(Weld(), 8, ISO, size="z5")
    stuck = Weld()
    stuck.SetSymmetric = lambda how: None
    with pytest.raises(SwError, match="the dashed line"):
        weld(stuck, ISO, ISO, size="z5")
    with pytest.raises(SwError, match="<WELD-FILL> is not drawn"):
        weld(Weld(knows=("<AWLD-",)), ISO, ISO, size="z5")


def test_the_other_side_of_a_weld(weld):
    """What is not named for the other side is as on the arrow side when the weld is of the same kind; '' leaves it out."""
    def below(**given):
        weld(w := Weld(), ISO, ISO, side="both", **given)
        return w.sides[False]

    fillet = {"size": "z5", "length": "3x50(100)"}
    assert below(**fillet, other={"size": "z3"}) == ("z3", "<WELD-FILL>", "3x50(100)") and below(**fillet, other={"length": ""}) == ("z5", "<WELD-FILL>", "")
    assert below(**fillet, other={"weld": "back"}) == ("", "<WELD-BACK>", "") and below(**fillet) == ("z5", "<WELD-FILL>", "3x50(100)")
    assert below(weld="v", size="8", other={"length": "50-100"}) == ("8", "<WELD-BUSV>", "50-100")


def test_a_weld_symbol_without_a_size_goes_beside_its_view(weld):
    r = weld(w := Weld(), ASME, ASME, weld="v", position=None)  # a groove weld needs none
    assert "warning" not in r and w.pos[0] + 0.003 < 0.095


# ------------------------------------------------------------------------------------------ notes with leaders

class Pointing(Note):
    """A note 21 mm wide with a leader from its left edge to a feature, as far as which its extent reaches; `sides` are the lines
    round its text, from its lower left corner."""

    GetLeaderCount = lambda s: 1
    GetLeaderPointsAtIndex = lambda s, i: (s.pos[0] - 0.0004, s.pos[1] + 0.003, 0, *s.feature, 0)  # it starts beside the line that is drawn
    GetExtent = lambda s: (*(min(p) for p in zip(s.pos, s.feature)), 0, *(max(p) for p in zip((s.pos[0] + 0.03, s.pos[1] + 0.004), s.feature)), 0)
    GetBalloonStyle = lambda s: s.style

    def __init__(self, feature, at, text="TEN LETTER", sides=(), arcs=()):
        super().__init__(text, *at)
        self.feature, self.arcs, self.style, self.heads = feature, arcs, C.swBS_Circular if sides or arcs else C.swBS_None, [(feature, (0, 1))]
        self.lines = lambda x, y: [*(((x + a, y + b), (x + c, y + d)) for (a, b), (c, d) in sides), ((x - 0.0006, y + 0.0031), feature)]


def test_the_leader_is_no_part_of_the_box_of_a_note(paper):
    """SolidWorks' measure of a note reaches down to what its leader points at, and the check would find it on the view."""
    box = lambda n: tuple(round(1000 * c, 1) for c in tc.note_box(n, n))
    assert box(Pointing((0.12, 0.12), (0.22, 0.2))) == (220, 200, 241, 204.7)
    flag = [((-0.0006, 0.0031), (-0.0006, 0.007)), ((-0.0006, 0.007), (0.006, 0.0035)), ((0.006, 0.0035), (-0.0006, 0.0031))]
    assert box(Pointing((0.12, 0.12), (0.22, 0.2), "7", flag)) == (219.4, 200, 226, 207)
    assert box(Pointing((0.12, 0.12), (0.22, 0.2), "7", arcs=[((0.221, 0.202), (0.221, 0.206))])) == (217, 198, 225, 206)
    assert box(Note("PLAIN", 0.05, 0.06)) == (50, 60, 80, 64)
    front = View("V1", (0.1, 0.1, 0.2, 0.15), [Pointing((0.12, 0.12), (0.22, 0.2))])
    assert told(paper([front, View("V2", (0.18, 0.165, 0.26, 0.185))])) == []  # the leader runs through no view that the check looks at


def test_a_new_note_goes_where_its_leader_is_clear(tidy, monkeypatch):
    """One dimension stands on the side nearest to what the note points at."""
    monkeypatch.setattr(SolidWorks, "app", SimpleNamespace(IsSame=lambda a, b: int(a is b)))
    note = Pointing((0.19, 0.14), (0.2, 0.15))
    drw = Drawing([View("V1", PLATE, [upright_dimension("D1@S", 0.232, 0.105, 0.175), note])])
    assert td._stand_beside(drw, note) is None and note.pos[0] == pytest.approx(PLATE[0] - 0.005 - 0.01 - 0.021)
    monkeypatch.setattr(td, "_drawing_area", lambda drw: (0.1, 0.1, 0.22, 0.18))
    assert "no free place" in td._stand_beside(drw, note)


# ------------------------------------------------------------------------------------------ cropped views

def test_a_crop_can_reach_past_the_view():
    """A strip or a half drawn taller than the view, and a circle centred beside it, crop it; what only its bounds touch does not."""
    view = (100, 100, 260, 160)
    meets = lambda crop: td._crop_meets(crop, view)
    assert meets([(150, 90), (200, 90), (200, 170), (150, 170)]) and meets([(180, 90), (270, 90), (270, 170), (180, 170)]) and meets((180, 165, 40))
    assert meets([(0, 0), (400, 0), (400, 300), (0, 300)]) and meets((180, 130, 5))
    assert not meets((180, 201, 40)) and not meets((90, 90, 14)) and not meets([(260, 100), (300, 100), (300, 160), (260, 160)])
    assert not meets([(90, 120), (90, 90), (104, 90)])  # a slanted side passes the corner of the view


def test_views_that_cannot_be_cropped(paper):
    """SolidWorks crops an exploded view to nothing, and tells no reason for one that a detail was made from."""
    def refused(kind=C.swDrawingStandardView, broken=False, exploded=False, details=0):
        view = View("V1", (0.1, 0.1, 0.2, 0.2), kind=kind)
        view.IsCropped, view.IsBroken, view.IsExploded, view.GetDetailCircleCount = lambda: False, lambda: broken, lambda: exploded, lambda: details
        with pytest.raises(SwError) as e:
            td._crop(None, None, view, (0.15, 0.15, 0.02))
        return str(e.value)

    assert "a detail view: V1" in refused(kind=C.swDrawingDetailView) and "a broken view: V1" in refused(broken=True) and "an exploded view: V1" in refused(exploded=True)
    assert "a detail view was made from it. Crop a view first" in refused(details=1)


def test_the_whole_view_again_keeps_what_was_drawn_in_it(paper, monkeypatch):
    """The command that takes a crop off leaves its outline drawn in the view, which tells of it only then."""
    view, drawn, cropped = View("V1", (0.18, 0.13, 0.22, 0.17)), [], []
    view.GetSketch = lambda: SimpleNamespace(GetSketchSegments=lambda: [s for s in drawn if s != "crop" or not cropped])
    view.IsCropped = lambda: bool(cropped)
    monkeypatch.setattr(SolidWorks, "app", SimpleNamespace(IsSame=lambda a, b: int(a == b)))
    monkeypatch.setattr(SW, "rebuild", lambda doc: True)
    monkeypatch.setattr(td, "_to_the_sheet", lambda drw: None)
    monkeypatch.setattr(td, "_delete", lambda doc, *things: [drawn.remove(t) for t in things])
    extension = SimpleNamespace(SelectByID2=lambda *a: True, RunCommand=lambda number, title: number != 1389 or cropped.clear())
    doc, drw = SimpleNamespace(ClearSelection2=lambda all_: None, Extension=extension), SimpleNamespace(ActivateView=lambda name: True)

    def whole():
        drawn[:], cropped[:] = ["centre line", "crop", "hatch boundary"], [True]
        return td._crop(doc, drw, view, None)

    assert whole() is None and drawn == ["centre line", "hatch boundary"]
    monkeypatch.setattr(td, "_delete", lambda doc, *things: False)
    assert "stayed behind in V1" in whole()
    extension.RunCommand = lambda number, title: True  # and nothing happens
    with pytest.raises(SwError, match="kept the crop of V1.*Remove Crop..$"):
        whole()
    assert drawn == ["centre line", "crop", "hatch boundary"]


@pytest.mark.parametrize("turn, name", [
    ((1, 0, 0, 0, 0, 1, 0, -1, 0), "*Top"), ((0, 0, 1, 0, 1, 0, -1, 0, 0), "*Right"), ((0, 0, -1, 0, 1, 0, 1, 0, 0), "*Left"),
    ((1, 0, 0, 0, 0, -1, 0, 1, 0), "*Bottom"), ((0.866, 0, 0.5, -0.5, 0, 0.866, 0, -1, 0), "")])
def test_a_projected_view_is_named_after_its_side(paper, turn, name):
    """The rotations are those SolidWorks gives; the last is a top view beside a front view that was turned."""
    view = View("Drawing View2", (0, 0, 0.1, 0.1), kind=C.swDrawingProjectedView, orientation="")
    view.ModelToViewTransform = SimpleNamespace(ArrayData=(*turn, 0, 0, 0, 1))
    assert td._orientation(view) == name
    view.Type = C.swDrawingSectionView
    assert td._orientation(view) == ""
