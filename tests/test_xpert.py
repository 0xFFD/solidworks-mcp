"""What the faces of a part are to DimXpert, on stand-in faces; the numbers are worked out by hand."""

from __future__ import annotations

import dataclasses
import itertools
import math
import re
from pathlib import Path
from types import SimpleNamespace

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest
import pywintypes

from solidworks_mcp import tools_drawing as td
from solidworks_mcp import xpert
from solidworks_mcp.com import SolidWorks
from solidworks_mcp.errors import SwError

UP = (0.0, 1.0, 0.0)


class Face:
    """A plane (`normal`) or a cylinder round an upright axis at x, z (mm), and the faces beside it."""

    def __init__(self, normal=None, at=(0, 0, 0), r=0.0, turn=360.0, hollow=True, by="ICE", axis=UP, cone=False):
        self.Normal, self.at, self.r, self.turn, self.hollow, self.by, self.beside = normal, tuple(v / 1000 for v in at), r / 1000, turn, hollow, by, []
        self.axis, self.cone, self.opened = axis, cone, False  # opened: what is beside a plane is openings in it, not its outline

    def GetSurface(self):
        return SimpleNamespace(IsPlane=lambda: self.Normal is not None, IsCylinder=lambda: self.r > 0, IsCone=lambda: self.cone, CylinderParams=(*self.at, *self.axis, self.r))

    def GetEdges(self): return [SimpleNamespace(GetTwoAdjacentFaces2=lambda f=f: (self, f)) for f in self.beside]
    def GetLoops(self): return [SimpleNamespace(IsOuter=lambda: not self.opened, GetEdges=self.GetEdges)]
    def GetUVBounds(self): return 0.0, math.radians(self.turn), 0.0, 0.01
    def FaceInSurfaceSense(self): return self.hollow
    def GetFeature(self): return SimpleNamespace(GetTypeName2=lambda: self.by)
    def GetClosestPointOn(self, *p): return (*self.at, 0.0, 0.0)
    def GetBox(self): return (*self.at, *self.at)
    def GetBody(self): return SimpleNamespace(GetFaces=lambda: self.body)


def joined(*faces):
    """The faces in a ring, each beside the next."""
    for a, b in zip(faces, (*faces[1:], faces[0])):
        a.beside.append(b)
        b.beside.append(a)
    return faces


@pytest.fixture(autouse=True)
def solidworks(monkeypatch):
    monkeypatch.setattr(xpert.SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(xpert.SW, "cast_all", lambda objects, iface: list(objects), raising=False)
    monkeypatch.setattr(SolidWorks, "app", SimpleNamespace(IsSame=lambda a, b: int(a is b)))


def test_the_faces_dimxpert_is_asked_about():
    said = lambda face: str(s) if (s := xpert.shape(face)) else None
    assert [said(f) for f in (Face((0, 1, 0)), Face((1, 0, 0), by="Chamfer"), Face(r=5), Face(r=8, hollow=False), Face(r=5, turn=90, hollow=False, by="Fillet"))] == [
        "plane", "chamfer", "Ø10 mm hole", "Ø16 mm boss", "R5 mm fillet"]
    one, other = joined(Face(r=5, turn=180), Face(r=5, turn=180, at=(0, 7, 0)))  # a bore from a STEP file
    one.beside.append(Face(r=8))
    assert [said(one), said(other)] == ["Ø10 mm hole"] * 2 and set(xpert.halves(one)) == {other} and xpert.halves(Face((0, 1, 0))) == []
    slot = joined(Face(r=3, turn=180, at=(80, 0, -20)), Face((0, 0, 1)), Face(r=3, turn=180, at=(92, 0, -20)), Face((0, 0, -1)))
    assert [said(f) for f in slot] == ["6 mm wide slot"] * 4
    bore, floor = joined(Face(r=4), Face((0, 1, 0)))
    around, bore.beside = Face((0, 1, 0)), [floor]
    around.beside, around.opened = [bore], True
    assert [said(floor), said(around)] == ["floor of a hole or slot", "plane"]
    # a cone or ball, a bore with a keyway, the corner of a pocket, and a slot that is open at one end
    pocket = joined(Face(r=4, turn=90), Face((0, 0, 1)), Face(r=4, turn=90, at=(20, 0, 0)), Face((-1, 0, 0)))
    opened = joined(Face(r=3, turn=180), Face((0, 0, 1)), Face((-1, 0, 0)), Face((0, 0, -1)))
    assert [said(f) for f in (Face(), Face(r=5, turn=330), pocket[0], opened[0])] == [None] * 4
    assert said(pocket[1]) == said(opened[1]) == "plane"


def test_holes_that_dimxpert_makes_a_pattern_of():
    """Those of one diameter that are parallel; the other half of the same bore, a boss and a hole across are none of them."""
    hole, other = Face(r=3.3), Face(r=3.3, at=(90, 0, 0), axis=(0.0, -1.0, 0.0))
    alone = [hole, Face(r=3.3, at=(0, 9, 0)), Face(r=3.3, at=(50, 0, 0), hollow=False), Face(r=3.3, at=(50, 0, 0), axis=(1.0, 0.0, 0.0)), Face(r=3.4, at=(50, 0, 0)), Face((0, 1, 0))]
    hole.body = alone
    assert not xpert.has_equals(hole)
    hole.body = [*alone, other]
    assert xpert.has_equals(hole)


def test_holes_with_a_head():
    """The floor of a counterbore stands between two bores on one axis; the face a hole starts from can have other holes in it."""
    top, bottom, step, bore, wide = Face((0, 1, 0)), Face((0, -1, 0)), Face((0, 1, 0)), Face(r=2.75), Face(r=5)
    joined(top, bore, bottom), top.beside.extend([Face(r=4, at=(30, 0, 0)), Face(r=8, hollow=False)])  # another hole, and the boss it is in
    assert xpert.head(bore) == ""
    bore.beside, step.beside = [step, bottom], [bore, wide]
    assert xpert.head(bore) == "flat"
    bore.body = [bore, wide, other := Face(r=2.75, at=(30, 0, 0))]
    assert not xpert.has_equals(bore), "one with a head is no equal of one without"
    other.beside, step.beside = [ring := Face((0, 1, 0))], [bore, wide]
    ring.beside = [Face(r=5, at=(30, 0, 0))]
    assert xpert.has_equals(bore)
    bore.beside = [sink := Face(cone=True), bottom]
    sink.beside = [bore, top]
    assert xpert.head(bore) == "conical"
    joined(half := Face(r=2.75, at=(0, 7, 0)), point := Face(cone=True), rest := Face(cone=True)), joined(bore, point)
    bore.beside = [top, point, rest]  # drilled, from a STEP file: the point of the drill stands on the wall alone
    assert half in point.beside and xpert.head(bore) == ""


def test_faces_of_two_parts_on_one_surface():
    """A plane may be larger and a bore deeper, but not elsewhere or of another diameter."""
    plane, bore, cone = Face((0, 1, 0), at=(5, 30, 5)), Face(r=5, at=(60, 0, -40)), Face(at=(1, 2, 3))
    for one, other, same in ((plane, Face((0, 1, 0), at=(9, 30, 80)), True), (plane, Face((0, 1, 0), at=(5, 35, 5)), False), (plane, Face((0, -1, 0), at=(5, 30, 5)), False),
                             (bore, Face(r=5, at=(60, 12, -40)), True), (bore, Face(r=6, at=(60, 0, -40)), False), (bore, Face(r=5, at=(61, 0, -40)), False), (bore, plane, False),
                             (cone, Face(at=(1, 2, 3)), True), (cone, Face(at=(1, 2, 4)), False)):
        assert xpert.same_surface(one, other) is same


BOTTOM, LEFT, BACK = (xpert.Shape("plane", p, n) for p, n in (((0.06, 0, -0.01), (0, -1, 0)), ((0, 0.015, -0.04), (-1, 0, 0)), ((0.06, 0.005, -0.08), (0, 0, -1))))
SLANT = xpert.Shape("chamfer", (0.06, 0.026, -0.0777), (0, 0.5, -math.sqrt(0.75)))  # cut 8 mm into the top and 8 tan 30 down the back
HOLE, CORNER = (xpert.Shape("hole", (x / 1000, 0, z / 1000), UP, d / 1000) for x, z, d in ((60, -40, 10), (15, -15, 6.6)))


def test_what_has_to_come_out():
    """Holes at 60, -40 and 15, -15 in a block with one corner at the origin; the slant leaves 150 degrees to the back."""
    mm = lambda *a: round(1000 * xpert.distance(*a)[0], 3)
    assert [mm(LEFT, HOLE), mm(HOLE, LEFT), mm(BACK, HOLE, "z"), mm(HOLE, CORNER), mm(HOLE, CORNER, "x"), mm(HOLE, CORNER, "z")] == [60, 60, 40, 51.478, 45, 25]
    assert mm(LEFT, xpert.Shape("plane", (0.12, 0.01, -0.04), (1, 0, 0))) == 120
    assert xpert.distance(HOLE, HOLE)[0] == 0
    assert [round(xpert.angle(*pair), 6) for pair in ((BACK, SLANT), (SLANT, xpert.Shape("plane", (0, 0.03, 0), UP)), (BOTTOM, LEFT))] == [150, 120, 90]


@pytest.mark.parametrize("a, b, along, says", [
    (LEFT, SLANT, None, "not parallel and have no distance"), (BOTTOM, HOLE, None, "axis is not parallel to the plane"), (LEFT, HOLE, "z", "not along z"),
    (HOLE, CORNER, "y", "do not stand across y"), (HOLE, xpert.Shape("boss", (0, 0, 0), (1.0, 0.0, 0.0), 0.01), None, "axes are not parallel")])
def test_faces_without_a_distance(a, b, along, says):
    with pytest.raises(SwError, match=says):
        xpert.distance(a, b, along)
    with pytest.raises(SwError, match="parallel and have no angle"):
        xpert.angle(LEFT, xpert.Shape("plane", (0.12, 0, 0), (1, 0, 0)))


def test_where_the_texts_stand():
    """Clear of a box of 120 x 30 x 80 mm, whose diagonal is 147.3 mm: 5 % of it out, and 4 % more for each line."""
    box, out = (0, 0, -0.08, 0.12, 0.03, 0), 0.05 * math.sqrt(0.12**2 + 0.03**2 + 0.08**2)
    assert xpert.spot(box, (0.02, 0, -0.015), axis=UP) == pytest.approx((0.02, 0, out))
    assert xpert.spot(box, (0.1, 0, -0.03), axis=UP) == pytest.approx((0.12 + out, 0, -0.03))
    assert xpert.spot(box, (0.03, 0, -0.04), (1, 0, 0), UP, line=1) == pytest.approx((0.03, 0, -0.08 - 1.8 * out))
    assert xpert.spot(box, (0.06, 0.02, -0.03), (1, 0, 0)) == pytest.approx((0.06, 0.03 + out, out))


def test_general_tolerances_of_other_lengths():
    """ISO 2768-1: 15 mm +/-0.2 is class m, in which 50 has 0.3 and 2.5 has 0.1; 0.05 at 6 mm is class f, which ends at 2000; 0.5 at 4 mm is class v, which begins at 3."""
    for length, limit, other, there in ((15, 0.2, 50, 0.3), (15, 0.2, 2.5, 0.1), (15, 0.2, 30, 0.2), (6, 0.05, 400, 0.2), (6, 0.05, 2500, None), (4, 0.5, 130, 2.5), (4, 0.5, 2, None), (15, 0.5, 50, 0.8),
                                        (15, 0.127, 50, None), (15, 0.2, 0.3, None), (5000, 0.2, 50, None)):
        assert xpert.general_like(length, limit, other) == there, (length, limit, other)


TYPES = {"Diameter": 109, "Depth": 103, "ChamferDepth": 105, "ChamferAngle": 105, "DistanceBetween": 101, "AngleBetween": 106, "Datum": 150, "Position": 201, "Perpendicularity": 212, "Parallelism": 211, "CircularRunout": 214, "Angularity": 210, "SurfaceProfile": 205, "Flatness": 215}
FACES = {"bottom": BOTTOM, "left": LEFT, "back": BACK, "slant": SLANT, "hole": HOLE, "corner": CORNER, "right": xpert.Shape("plane", (0.12, 0.01, -0.04), (1.0, 0.0, 0.0)),
         "corner 2": xpert.Shape("hole", (0.105, 0, -0.015), UP, 0.0066), "blind": xpert.Shape("hole", (0.035, 0.018, -0.06), UP, 0.008), "floor": xpert.Shape("floor", (0.035, 0.018, -0.06), UP), "hole, other half": HOLE,
         "tapped": xpert.Shape("hole", (0.09, 0, -0.06), UP, 0.005)}
FEATURES = {"bottom": "Plane1", "left": "Plane2", "back": "Plane3", "slant": "Plane4", "right": "Plane5", "hole": "Simple Hole1", "blind": "Simple Hole2", "corner": "Simple Hole3", "corner 2": "Simple Hole4",
            "tapped": "Simple Hole5", "hole, other half": "Simple Hole9"}  # DimXpert takes the halves of a bore for two holes
EQUAL = "corner", "corner 2"


class Options(dict):
    """The DimXpert options of a document: a scheme gives limits of 0.127 as long as the kind has not the general tolerances of a class."""

    refuses: tuple[str, ...] = ()

    def SetUserPreferenceInteger(self, option, no, value):
        if option not in self.refuses:
            self[option] = value
        return option not in self.refuses

    def GetUserPreferenceInteger(self, option, no): return self.get(option, 1)

    def limits(self, kind, nominal):
        """ISO 2768-1, fine and medium, for lengths of 6 to 120 mm; None where the kind has limits of its own."""
        if self.GetUserPreferenceInteger(f"swPartDimXpert{kind}TolType", 0) != 2 or self.GetUserPreferenceInteger("swPartDimXpertToleranceMethod", 0) != 1:
            return None
        fine = self.GetUserPreferenceInteger("swPartDimXpertGeneralToleranceClass", 0) == 0
        half = 1.0 if kind == "LocationAngle" else (0.1 if fine else 0.2) if nominal <= 30 else (0.15 if fine else 0.3)
        return half, -half


class Gtol:
    """A frame of DimXpert: empty and in the form of data at first. Filled, one that turns a feature is not in the scheme until the next rebuild."""

    def __init__(self, put): self.segments, self.put = [""], put
    def GetFormat(self): return 2
    def ConvertFormat(self): return 1  # it is data already
    def AddFrame(self): return self.segments.append("") is None
    def GetFrame(self, i): return SimpleNamespace(GetSymbolXml=lambda: self.segments[i - 1], SetSymbolXml=lambda xml: self.fill(i, xml))

    def fill(self, i, xml):
        self.segments[i - 1] = xml
        self.put.away = self.put.kind not in ("Position", "Flatness")
        return True

    def stays(self):
        """DimXpert has a material condition only beside the size it goes by, that of the feature or of the datum, and a runout only to an axis."""
        there, xml = self.put.scheme.all, self.segments[0]
        datums = {a.letter: a.on for a in there if a.letter}
        goes_by = [datums[d] for d in re.findall("<DatumLetter>(.)</DatumLetter><DatumMaterialCondition>", xml)] + ([self.put.on] if "<MaterialCondition>" in xml else [])
        return all(any(a.kind == "Diameter" and a.on is on for a in there) for on in goes_by) and (
            self.put.kind != "CircularRunout" or any("Hole" in datums[d].Name for d in re.findall("<DatumLetter>(.)", xml)))

    def GetFrameValues(self, i): return ("", "", *(re.findall("<DatumLetter>(.)", self.segments[i - 1]) if i <= len(self.segments) else []), "", "", "")[:5]
    def values(self): return [float(m.group(1)) if (m := re.search("ToleranceValue>([^<]*)", xml)) else 0.5 for xml in self.segments]


class Tag:
    """The symbol of a datum, which is of no use any more after a rebuild."""

    def __init__(self, put): self.on = put.scheme.until_rebuilt(lambda: put)

    def GetLabel(self): return self.on().letter
    def SetLabel(self, letter): return self.on().relabel(letter)
    def GetAnnotation(self): return self.on().GetDisplayEntity()


class Put:
    """An annotation that DimXpert made on a feature. Its name follows a new letter, feature or value at the next rebuild only."""

    def __init__(self, scheme, kind, on, nominal=0.0, origin=None, way=None, basic=False, beside=None):
        self.scheme, self.kind, self.on, self.nominal, self.OriginFeature, self.way = scheme, kind, on, nominal, origin, way
        self.Type, self.number = TYPES[kind], next(scheme.numbers)
        general = self.general()
        self.DimensionType, self.limits = 8 if basic else 2 if general else 10, general or (0.127, -0.127)
        letter = scheme.letter if kind == "Datum" else ""
        self.shows, self.away = Tag(self) if letter else Gtol(self) if self.Type > 200 else None, False
        self.letter = self.Identifier = letter
        self.shown = beside.shown if beside else SimpleNamespace(GetName=lambda: f"Item{self.number}", GetType=lambda: 6 if self.Type > 200 else 2 if letter else 5,
                                                                 GetSpecificAnnotation=lambda: self.shows, SetPosition2=self.move)
        self.name()

    def general(self):
        return self.scheme.options.limits({"Diameter": "SizeDiameter", "Depth": "SizeDepth", "DistanceBetween": "LocationDistance", "AngleBetween": "LocationAngle"}.get(self.kind), self.nominal)

    def name(self):
        self.Identifier = self.letter
        self.Name = f"{self.kind}{self.number}@{self.on.Name}" + (f"({self.letter or f'{self.nominal:g}'})" if self.Type < 200 else "")

    def relabel(self, letter):
        self.letter = letter if letter in self.scheme.takes else self.letter
        return True

    def move(self, *to):
        assert "Chamfer" not in self.kind and len(to) == 3, "the text of a chamfer has no place any more when it is moved"
        return True

    def GetDisplayEntity(self): return self.shown
    def GetNominalValue(self): return self.nominal
    def GetOriginFeature(self, feature, usage): return True, self.OriginFeature, 0
    def GetDirectionVector(self, *_): return True, *self.way
    Feature = property(lambda self: self.on)


class Scheme:
    """The DimXpert scheme of a block, as SolidWorks 2026 makes one: nearly every call answers False, a hole gets the depth it has, the size of
    one of two equal holes makes a pattern that a frame goes on too, but a distance does not, and what is there already stops everything at a message box."""

    def __init__(self):
        self.all, self.picked, self.calls, self.numbers, self.takes, self.options, self.count = [], [], [], itertools.count(1), "ABCDEFGH", Options(), iter("ABCDEFGHIJK")
        self.letter, self.built, self.out, self.none = "A", 0, {}, "IOQX"  # the datums that show in the model and are not in the scheme, each with the one it put out
        self.unit, self.beside = 1.0, []  # mm in the unit that a frame has its numbers in, and the symbols of add_datum and add_geometric_tolerance
        self.found: list = []
        self.features = {name: self.feature(name, [f for f in FACES if FEATURES.get(f) == name]) for name in FEATURES.values()}
        self.pattern = self.feature("Hole Pattern1", EQUAL, [self.features[FEATURES[f]] for f in EQUAL])

    def feature(self, name, faces, subs=()):
        return SimpleNamespace(Name=name, GetFaces=lambda: list(faces), subs=subs, GetSubFeatures=lambda: subs, GetAppliedFeatureCount=lambda: 0,
                               GetAppliedAnnotationCount=lambda: len([a for a in self.annotations if a.on.Name == name]),
                               GetAppliedAnnotations=lambda: [a for a in self.annotations if name in (a.on.Name, a.OriginFeature and a.OriginFeature.Name)])

    def datums(self): return [a for a in self.annotations if a.letter] + list(self.out)
    annotations = property(lambda self: [a for a in self.all if not a.away])
    def symbols(self): return [a.shown for a in (*self.all, *self.out) if a.GetDisplayEntity()] + self.beside
    def tags(self): return {a.shown.GetName(): a.shows for a in self.datums()} | {a.GetName(): a.GetSpecificAnnotation() for a in self.beside if a.GetType() == 2}

    def take(self, others):
        """Annotations of another scheme, on the same features here. A general tolerance goes by the class in the options here."""
        for a in others:
            self.letter = a.letter
            new = self.put(a.kind, self.features[a.on.Name], nominal=a.nominal)
            if a.DimensionType != 2:
                new.limits, new.DimensionType = a.limits, a.DimensionType
        return self.annotations
    def GetAnnotations(self): return tuple(self.annotations)
    def GetFeatures(self): return list(self.found)
    def GetFeatureCount(self): return len(self.GetFeatures())
    def GetDimOption(self): return SimpleNamespace(DimensionPositionOption2=0)
    def DeleteAllTolerances(self): self.all.clear(), self.found.clear()
    def on(self, i=0): return self.features[FEATURES[self.picked[i]]]

    def whole(self, option=None):
        """What a datum, a size or a frame goes on: the pattern of two equal holes, but one of them that is asked for alone, or that a frame finds in the scheme by itself."""
        if self.picked[0] not in EQUAL or option and option.FeatureSelectorOptions.value == [5]:
            return self.on()
        if self.pattern.GetAppliedAnnotations() or option is None and self.pattern in self.found:  # for a frame also one that has nothing on it any more
            return self.pattern
        by_itself, others = [a.kind for a in self.on().GetAppliedAnnotations()], any(a.DimensionType != 8 for f in self.pattern.subs for a in f.GetAppliedAnnotations())
        if option is None and ({"Datum", "Diameter"} & {*by_itself} or by_itself and not others):
            return self.on()
        if by_itself and option or others:
            pytest.fail("nobody has seen what becomes of the places, sizes and datums of single holes in a pattern")
        return self.pattern

    def put(self, kind, on, **more):
        self.calls.append(kind)
        if more.get("origin") is None and any(a.kind == kind and a.on is on for a in self.all):
            pytest.fail(f"SolidWorks stands at a message box: {kind} of {on.Name} again")
        self.all.append(Put(self, kind, on, **more))
        self.found += [f for f in (*getattr(on, "subs", ()), on, more.get("origin")) if f is not None and f not in self.found]  # and they stay when it is removed
        return self.all[-1]

    def held(self, on): return [a for a in self.annotations if a.on is on and a.OriginFeature is not None and a.DimensionType != 8]

    def InsertDatum(self, option):
        """The letters are counted on, whatever a datum is called now. When another datum has the counted one both are out of the scheme until
        the new one is deleted, and with a letter that is none for DimXpert a datum is out until a rebuild finds it with another."""
        on = self.whole(option)
        if self.held(on):
            pytest.fail("SolidWorks stands at a message box: Added tolerance has overconstrained the part")
        if any(a.letter != a.Identifier for a in self.datums()):
            pytest.fail("a datum whose new letter DimXpert does not know yet can be lost")
        self.letter = next(self.count)
        twin = next((i for i, a in enumerate(self.all) if a.letter == self.letter), None)
        new = self.put("Datum", on)
        if twin is not None or self.letter in self.none:
            self.all.remove(new)
            self.out[new] = [] if twin is None else [(twin, self.all.pop(twin))]

    def until_rebuilt(self, does):
        built = self.built

        def call(*a):
            if self.built != built:
                raise pywintypes.com_error(-2147417848, "The object invoked has disconnected from its clients.", None, None)
            return does(*a)
        return call

    def rebuild(self, top):
        self.built += 1
        for a in [*self.all, *self.out]:
            a.away = a.Type > 200 and not a.shows.stays()
            a.name()
            a.shows = Tag(a) if a.letter else a.shows
            a.limits = a.DimensionType == 2 and a.general() or a.limits
        for a in [a for a in self.out if a.letter not in self.none]:
            self.all.append(a)  # the one it put out is lost now
            del self.out[a]

    def delete(self, doc, *shown):
        assert None not in shown, "'NoneType' object has no attribute 'QueryInterface'"
        self.all[:] = [a for a in self.all if a.shown not in shown]
        for a in [a for a in self.out if a.shown in shown]:
            for i, twin in self.out.pop(a):
                self.all.insert(i, twin)

    def InsertGtol(self, kind): return self.put({0: "Flatness", 1: "Position", 2: "Perpendicularity", 3: "Parallelism", 4: "CircularRunout", 5: "Angularity", 6: "SurfaceProfile"}[kind], self.whole())

    def InsertSizeDimension(self, option):
        if self.picked[0] == "slant":
            self.put("ChamferAngle", self.on(), nominal=30.0, beside=self.put("ChamferDepth", self.on(), nominal=8.0))
            return False
        if self.picked[0] == "tapped" and (last := [a for a in self.annotations if a.kind in ("Diameter", "Depth")]):
            last[-1].limits, last[-1].DimensionType = (0.127, -0.127), 10  # the size made last before it
        size = self.put("Diameter", self.whole(option), nominal=1000 * FACES[self.picked[0]].size)
        if self.picked[0] == "blind":
            self.put("Depth", self.on(), nominal=12.0, beside=size)
        return False

    def InsertLocationDimension(self, option, basic=False):
        value, way = xpert.distance(*(FACES[f] for f in self.picked), " xyz"[option.DimensionPositionOption2].strip() or None)
        if not basic and [a.kind for a in self.annotations if a.on is self.on(1) and a.kind in ("Position", "Perpendicularity", "Datum")] + [a for a in self.pattern.GetAppliedAnnotations() if a.kind == "Position" and self.picked[1] in EQUAL]:
            pytest.fail("SolidWorks stands at a message box: Added tolerance has overconstrained the part")
        self.put("DistanceBetween", self.on(1), nominal=1000 * value, origin=self.on(), way=way, basic=basic)
        return False

    def InsertAngleDimension(self, option):
        self.put("AngleBetween", self.on(1), nominal=xpert.angle(*(FACES[f] for f in self.picked)), origin=self.on())

    def InsertBasicDimension(self, option): return self.InsertLocationDimension(option, basic=True)


@pytest.fixture
def scheme(monkeypatch):
    """A block whose faces are the names in FACES: scheme.add(...) puts things on it by dimxpert(action='add')."""
    part = Scheme()
    names = {f"swDimXpertDimTol_{k}": TYPES.get(k, 900) for k in ("Diameter", "Depth", "DistanceBetween", "AngleBetween", "CompositeDistanceBetween", "PatternAngleBetween", "AngleBetweenCircular")}
    numbers = {f"swDimXpertGtolType_{k}": i for i, k in enumerate(("Flatness", "Position", "Perpendicularity", "Parallelism", "CircularRunout", "Angularity", "SurfaceProfile"))} | {f"swDimXpertDimensionPositionOption_{k}": i for i, k in enumerate("NXYZ")}
    options = {name: name for name in ("swPartDimXpertToleranceMethod", "swPartDimXpertGeneralToleranceClass", *(f"swPartDimXpert{k}TolType" for k in td._LIMITS_BY_KIND))}
    monkeypatch.setattr(xpert.SW, "_C", SimpleNamespace(**names, **numbers, **options, swPartDimXpertToleranceMethod_GeneralTolerance=1, swDimXpertGeneralTolClass_Fine=0, swDimXpertGeneralTolClass_Medium=1,
                                                        swDimXpertTolType_GeneralOrBlock=2, swDetailingNoOptionSpecified=0, swDimXpertDatum=150, swDimXpertDimTolType_NoTolerance=8, swDimXpertFeatureSelectorOption_Default=-1, swDimXpertFeatureSelectorOption_SimpleHole=5,
                                                        swDimXpertDimTol_ChamferDimension=105, GTOL_SW2022=2, swDisplayDimension=5, swGTol=6, swDatumTag=2, swDatumTargetSym=3, swSFSymbol=7, swWeldSymbol=8))

    def implements(obj, iface):
        kind = getattr(obj, "kind", "")
        if iface == "IDimXpertDimensionTolerance":
            return obj if TYPES.get(kind, 999) < 150 else None
        if iface.endswith("DimTol"):
            return obj if iface == f"IDimXpert{kind}DimTol" else None
        if iface == "IDimXpertPatternFeature":
            return obj if getattr(obj, "subs", ()) else None
        return obj if iface in ("IAnnotation", "IFace2") else None

    def rows(doc, part):
        return [{"name": a.Name, "kind": a.kind} | ({"label": a.Identifier} if a.letter else {"tolerance": part.unit * a.shows.values()[0], **({"lower": part.unit * a.shows.values()[1]} if len(a.shows.segments) > 1 else {})}
                if a.shows else {"nominal": round(a.nominal, 3), **({"basic": True} if a.DimensionType == 8 else dict(zip(("plus", "minus"), a.limits))), **({"general": True} if a.DimensionType == 2 else {})}) for a in part.annotations]

    def set_tolerances(doc, wanted):
        for a in part.annotations:
            if spec := wanted.get(a.Name):
                a.limits, a.DimensionType = (spec["upper"], spec["lower"]) if "upper" in spec else (spec["plus"], -spec.get("minus", spec["plus"])), 10
        return {"annotations": rows(doc, part)}

    doc = SimpleNamespace(Extension=part.options, ClearSelection2=lambda all_: part.picked.clear(), ForceRebuild3=part.rebuild)
    monkeypatch.setattr(xpert.SW, "active", lambda kind: doc)
    monkeypatch.setattr(xpert.SW, "part", lambda doc: SimpleNamespace(GetPartBox=lambda exact: (0, 0, -0.08, 0.12, 0.03, 0)))
    monkeypatch.setattr(xpert.SW, "try_cast", implements)
    monkeypatch.setattr(SolidWorks, "app", SimpleNamespace(IsSame=lambda a, b: int(a == b)))
    monkeypatch.setattr(xpert, "shape", FACES.get)
    monkeypatch.setattr(xpert, "has_equals", lambda face: face in EQUAL)
    monkeypatch.setattr(xpert, "head", lambda face: "")
    monkeypatch.setattr(xpert, "halves", lambda face: [f for f in ("hole", "hole, other half") if f != face] if face.startswith("hole") else [])
    monkeypatch.setattr(td.g, "resolve", lambda doc, name: Pick(name, part.until_rebuilt(part.picked.append)))
    monkeypatch.setattr(td, "_dimxpert_part", lambda doc, create=True: part)
    monkeypatch.setattr(td, "_datum_tags", lambda doc: part.tags())
    monkeypatch.setattr(td.pmi, "annotations", lambda doc: part.symbols())
    monkeypatch.setattr(td.pmi, "_frame", lambda a: {"modifiers": "Ø(M)" if "<MaterialCondition>" in a.shows.segments[0] else "Ø",
                                                              "datums": " | ".join(d + ("(M)" if m else "") for d, m in re.findall("<DatumLetter>(.)</DatumLetter>(<DatumMaterialCondition>)?", a.shows.segments[0]))})
    monkeypatch.setattr(td, "_length_unit", lambda doc: (part.unit, "mm" if part.unit == 1 else "in"))
    monkeypatch.setattr(td, "_to_degrees", lambda a, nominal: 1.0)
    monkeypatch.setattr(td, "_dimxpert_annotations", rows)
    monkeypatch.setattr(td, "_dimxpert_set_tolerances", set_tolerances)
    monkeypatch.setattr(td, "_delete", part.delete)
    part.add = lambda *what, **more: td.dimxpert(action="add", add=[dict(w) for w in what], **more)
    return part


@dataclasses.dataclass
class Pick:
    """A face by its name, as geometry.Ref. After a rebuild it is of no use any more."""

    obj: str
    pick: object
    kind: str = "face"

    def select(self, doc): self.pick(self.obj)


def symbol(name, kind, *letters):
    """A datum (kind 2) or a frame (6) that is on the model beside the scheme."""
    return SimpleNamespace(GetName=lambda: name, GetType=lambda: kind, GetSpecificAnnotation=lambda: SimpleNamespace(GetLabel=lambda: letters[0], GetFrameValues=lambda i: ("0.1", "", *letters, "", "")[:5] if i == 1 else None))


def datum(face, label, **more): return {"kind": "datum", "face": face, "label": label, **more}
def size(face, **limits): return {"kind": "size", "face": face, **limits}
def place(a, b, **more): return {"kind": "location", "from": a, "to": b, **more}
def position(face, *datums, **more): return {"kind": "position", "face": face, "tolerance": 0.12, "datums": list(datums), **more}
def turned(kind, face, *datums, **more): return {"kind": kind, "face": face, "tolerance": 0.05, "datums": list(datums), **more}


def test_single_things_put_on_a_part(scheme):
    """Whatever the order they are given in, datums come first and frames last; limits go to the size they are for, and a frame is data that DimXpert reads."""
    out = scheme.add(position("hole", "A", "B(M)", diameter_zone=True, material_condition="mmc", composite={"tolerance": 0.05, "datums": ["A"]}), place("left", "hole", basic=True),
                     size("blind", sizes={"Depth": {"plus": 0.3, "minus": 0.2}}), size("hole", plus=0.05, minus=0), datum("bottom", "A"), datum("blind", "B"), place("left", "right", plus=0.2))
    assert scheme.calls == ["Datum", "Datum", "Diameter", "Depth", "Diameter", "DistanceBetween", "DistanceBetween", "Position"]
    rows = {re.sub(r"\d*@", "@", r["name"]): r for r in out["annotations"]}
    assert len(rows) == len(out["added"]) == 8 and rows["Datum@Plane1(A)"]["label"] == "A" and rows["Datum@Simple Hole2(B)"]["label"] == "B"
    limits = {n: (r["plus"], r["minus"]) for n, r in rows.items() if "plus" in r}
    assert limits == {"Diameter@Simple Hole1(10)": (0.05, 0), "Diameter@Simple Hole2(8)": (0.127, -0.127), "Depth@Simple Hole2(12)": (0.3, -0.2), "DistanceBetween@Plane5(120)": (0.2, -0.2)}
    assert rows["DistanceBetween@Simple Hole1(60)"]["basic"] and (rows["Position@Simple Hole1"]["tolerance"], rows["Position@Simple Hole1"]["lower"]) == (0.12, 0.05)
    frame = scheme.annotations[-1].shows.segments
    assert frame == ["<GtolFrame><ToleranceSymbol>GTOL-POSI</ToleranceSymbol><ToleranceRangeInfo><PrimaryToleranceValue>0.12</PrimaryToleranceValue><PrimaryRangeSymbol>phi</PrimaryRangeSymbol>"
                     "</ToleranceRangeInfo><MaterialCondition><MaximumMaterialCondition>true</MaximumMaterialCondition></MaterialCondition><DatumCompartment><DatumDetail><DatumLetter>A</DatumLetter>"
                     "</DatumDetail></DatumCompartment><DatumCompartment><DatumDetail><DatumLetter>B</DatumLetter><DatumMaterialCondition>MaximumMaterialCondition</DatumMaterialCondition></DatumDetail>"
                     "</DatumCompartment></GtolFrame>",
                     "<GtolFrame><ToleranceSymbol></ToleranceSymbol><ToleranceRangeInfo><PrimaryToleranceValue>0.05</PrimaryToleranceValue><PrimaryRangeSymbol>phi</PrimaryRangeSymbol></ToleranceRangeInfo>"
                     "<MaterialCondition><MaximumMaterialCondition>true</MaximumMaterialCondition></MaterialCondition><DatumCompartment><DatumDetail><DatumLetter>A</DatumLetter></DatumDetail></DatumCompartment></GtolFrame>"]
    assert len(scheme.add(datum("back", "C"))["added"]) == 1 and len(scheme.annotations) == 9


def test_frames_on_an_inch_part(scheme):
    """A frame has its numbers as text with four decimals of an inch: 0.12 mm is .0047 in there, which is 0.11938 mm, and 0.05 mm is .0020."""
    scheme.unit = 25.4
    row = scheme.add(datum("bottom", "A"), position("hole", "A", composite={"tolerance": 0.05}))["annotations"][-1]
    assert (row["tolerance"], row["lower"]) == pytest.approx((0.11938, 0.0508)) and re.findall("ToleranceValue>([^<]+)", "".join(scheme.annotations[-1].shows.segments)) == [".0047", ".002"]


def test_letters_and_texts_of_what_is_added(scheme):
    """A letter that is given out of turn is not in the way of the next datum, nor is one that DimXpert counts and does not take. The two sizes in the text of a chamfer are two."""
    out = scheme.add(datum("bottom", "A"), datum("left", "C"), datum("back", "B"), datum("hole", "E"), size("slant", sizes={"ChamferAngle": {"plus": 1}}))
    assert [r["label"] for r in out["annotations"][:4]] == ["A", "C", "B", "E"] and [re.sub(r"\d+@.*", "", n) for n in out["added"]] == ["ChamferAngle", "ChamferDepth", *["Datum"] * 4]
    assert [(r["plus"], r["minus"]) for r in out["annotations"][4:]] == [(0.127, -0.127), (1, -1)]
    scheme.count, was = iter("BCII"), scheme.GetAnnotations()
    assert [r["label"] for r in scheme.add(datum("blind", "F"))["annotations"] if "label" in r] == ["A", "C", "B", "E", "F"] and scheme.GetAnnotations()[:-1] == was
    scheme.takes, scheme.none, was = "W", "IOQXW", scheme.GetAnnotations()
    with pytest.raises(SwError, match=r"entry 1 .datum.: DimXpert made nothing of it. Nothing was added"):
        scheme.add(datum("right", "W"))
    assert scheme.GetAnnotations() == was and not scheme.out


@pytest.mark.parametrize("there, what, says", [
    ([datum("bottom", "A")], datum("bottom", "B"), r"entry 1 \(datum\): the scheme has Datum1@Plane1\(A\) for that already; action='remove' takes it off"),
    ([datum("bottom", "A")], datum("left", "A"), "datum A is on the model already"),
    ([size("corner")], size("corner 2"), r"has Diameter1@Hole Pattern1\(6.6\) for that already"),
    ([datum("bottom", "A"), position("hole", "A")], position("hole", "A"), "has Position2@Simple Hole1 for that already"),
    ([datum("bottom", "A"), position("hole", "A")], turned("perpendicularity", "hole", "A"), "Position2@Simple Hole1 says already where this is .*composite="),
    ([datum("bottom", "A"), turned("parallelism", "left", "A")], turned("perpendicularity", "left", "A"), "Parallelism2@Plane2 says already where"),
    ([datum("bottom", "A"), position("hole", "A")], place("left", "hole", plus=0.1), r"Position2@Simple Hole1 has the tolerance .*basic: true"),
    ([place("left", "hole")], place("hole", "left", basic=True), r"has DistanceBetween1@Simple Hole1\(60\) for that already"),
    ([datum("bottom", "A"), place("left", "hole"), place("back", "hole")], position("hole", "A"), r"DistanceBetween2@.*\(60\), DistanceBetween3@.*\(40\) has limits for where this is. A feature takes either those or a position frame"),
    ([place("left", "hole"), place("left", "right")], place("hole", "right", plus=0.1), r"DistanceBetween2@Plane5\(120\) holds the face given as to with its limits already"),
    ([place("left", "hole"), place("left", "right")], place("hole", "right", basic=True), "holds the face given as to"),
    ([size("corner"), place("left", "corner")], place("left", "corner 2", plus=0.1), r"DistanceBetween2@Simple Hole3\(15\) holds another hole of the same pattern .*alone: true"),
    ([place("hole", "corner", along="x"), place("corner", "blind", along="x")], place("blind", "hole", along="x", plus=0.1), r"DistanceBetween\d@.*, DistanceBetween\d@.* give that already with their limits"),
    ([datum("bottom", "A"), {"kind": "perpendicularity", "face": "left", "tolerance": 0.1, "datums": ["A"]}], place("left", "hole", plus=0.1), "is on the face that this is measured from.*add_geometric_tolerance"),
    ([datum("bottom", "A"), place("left", "hole")], {"kind": "perpendicularity", "face": "left", "tolerance": 0.1, "datums": ["A"]}, "is measured from this face.*add_geometric_tolerance"),
    ([place("left", "hole", plus=0.1)], datum("hole", "A"), r"DistanceBetween1@Simple Hole1\(60\) holds this already with its limits, and a datum on it"),
    ([datum("hole", "A")], place("left", "hole", plus=0.1), r"the face given as to is Datum1@Simple Hole1\(A\), and a datum with limits on its place"),
    ([place("left", "corner")], size("corner"), r"a pattern of the Ø6.6 mm hole and its equals, and DistanceBetween1@Simple Hole3\(15\) is on one of them"),
    ([{"kind": "angle", "from": "back", "to": "slant"}], {"kind": "angle", "from": "slant", "to": "back", "plus": 1}, "for that already"),
    ([size("corner")], place("corner", "corner 2", plus=0.1), "both holes are in Hole Pattern1. .*alone: true"),
    ([size("corner")], size("corner 2", alone=True), r"has Diameter1@Hole Pattern1\(6.6\) for that already"), ([], size("slant", alone=True), "alone is for a plain hole"),
    ([size("corner")], datum("corner 2", "B", alone=True), r"Diameter1@Hole Pattern1\(6.6\) is on the pattern that this hole belongs to. Leave alone out"),
    ([datum("corner", "B", alone=True)], datum("corner 2", "C"), r"Datum1@Simple Hole3\(B\) is on one of them. Give alone: true for a datum of this hole only"),
    ([place("left", "corner", basic=True)], size("corner"), r"a pattern of the Ø6.6 mm hole and its equals, and DistanceBetween1@Simple Hole3\(15\) is on one of them"),
    ([datum("bottom", "A"), size("corner", alone=True)], position("corner 2", "A"), r"Diameter2@Simple Hole3\(6.6\) is on one of them. For a frame on this hole only add .*{'kind': 'size', 'face': 'corner 2', 'alone': true}"),
    ([datum("slant", "A")], size("slant"), r"Datum1@Plane4\(A\) takes this face as a plane already"), ([size("slant")], datum("slant", "A"), r"Chamfer\w+@Plane4.* places this face already, .*add_datum\."),
    ([datum("bottom", "A"), size("slant")], turned("angularity", "slant", "A"), r"Chamfer\w+@Plane4.* places this face already, .*add_geometric_tolerance\."),
    ([size("corner", alone=True)], size("corner 2"), r"Diameter1@Simple Hole3\(6.6\) is on one of them. Give alone: true"),
    ([size("corner"), position("corner")], place("left", "corner 2", plus=0.1), "Position2@Hole Pattern1 has the tolerance"),
    ([], position("hole", "A"), "A is no datum of the scheme"),
    ([], {"kind": "flatness", "face": "hole", "tolerance": 0.1}, "a Ø10 mm hole DimXpert is asked for position, .* not flatness"),
    ([], {"kind": "perpendicularity", "face": "left", "tolerance": 0.1}, "says nothing without"),
    ([], position("hole", "A-B"), "two datums in one cell"),
    ([], size("bottom"), "is a plane, which has no size"), ([], size("floor"), "is a floor of a hole or slot, which has no size"),
    ([], place("left", "hole", along="z"), "entry 1 .location.: the distance to a plane .* not along z"), ([], place("bottom", "hole"), "axis is not parallel"),
    ([], place("hole", "corner", along="w"), "along is 'x', 'y' or 'z'"), ([], place("bottom", "floor"), "not to a floor"), ([], place("left", "left"), "one face"),
    ([], place("left", "hole", basic=True, plus=0.1), "a basic dimension has no limits"), ([], size("hole", plus=-1), "how far the size may go above"),
    ([], size("hole", plus=1, sizes={"Depth": {"plus": 1}}), "where there are several"), ([], {"kind": "angle", "from": "left", "to": "hole"}, "between two planes"),
    ([], {"kind": "datum", "face": "nothing", "label": "A"}, "neither a plane, a whole hole"), ([], datum("bottom", "I"), "without I, O and Q"), ([], datum("bottom", "x"), "the letter X does not stay"),
    ([], {"kind": "bore"}, "kind is one of datum, size, location, angle, flatness, profile_surface, angularity, perpendicularity, parallelism, position, cylindricity, circular_runout, not 'bore'"), ([], size("hole", label="A"), "takes face, plus"), ([], {"kind": "location", "from": "left"}, "needs to, a face"),
])
def test_what_solidworks_is_not_asked(scheme, there, what, says):
    """What DimXpert would answer with a message box, or make something else of, is refused before; the scheme stays as it was."""
    if there:
        scheme.add(*there)
    was, asked = scheme.GetAnnotations(), len(scheme.calls)
    with pytest.raises(SwError, match=says):
        scheme.add(what)
    assert scheme.GetAnnotations() == was and len(scheme.calls) == asked


def test_places_that_are_not_held_twice(scheme):
    """Two directions of one hole, and a hole and a side from the one that is placed so."""
    out = scheme.add(place("left", "hole", plus=0.1), place("back", "hole", plus=0.1), place("hole", "corner", along="x", plus=0.1), place("hole", "corner", along="z", plus=0.1), place("hole", "right", plus=0.1))
    assert [r["nominal"] for r in out["annotations"]] == [60, 40, 45, 25, 60]


def test_places_of_single_holes_among_equals(scheme):
    """Each of two equal holes has a size and a place of its own when they are asked for alone."""
    out = scheme.add(place("left", "corner", plus=0.1), size("corner", alone=True, plus=0.05), size("corner 2", alone=True), place("corner", "corner 2", plus=0.2))
    assert [(re.sub(r"\d+@", "@", r["name"]), r["plus"]) for r in out["annotations"]] == [
        ("Diameter@Simple Hole3(6.6)", 0.05), ("Diameter@Simple Hole4(6.6)", 0.127), ("DistanceBetween@Simple Hole3(15)", 0.1), ("DistanceBetween@Simple Hole4(90)", 0.2)]


def test_what_a_frame_on_equal_holes_is_for(scheme):
    """The pattern when that has the size, and one hole when only basic distances to it are in the scheme."""
    what = datum("bottom", "A"), place("left", "corner", basic=True), position("corner", "A")
    assert re.fullmatch(r"Position\d+@Simple Hole3", scheme.add(*what)["added"][-1])
    scheme.DeleteAllTolerances()
    assert re.fullmatch(r"Position\d+@Hole Pattern1", scheme.add(*what, size("corner 2"))["added"][-1])


def test_single_holes_after_a_pattern(scheme):
    """Two dowel holes as datums B and C. The pattern that a size was on before stays in the scheme with nothing on it and is in the way of a frame only, which
    DimXpert would put on all of its holes. It goes with the last annotation."""
    remove = lambda *names: td.dimxpert(action="remove", remove=list(names))
    remove(scheme.add(datum("bottom", "A"), size("corner"))["added"][1])
    assert [f.Name for f in scheme.GetFeatures()] == ["Plane1", "Simple Hole3", "Simple Hole4", "Hole Pattern1"]
    dowels = datum("corner", "B", alone=True), datum("corner 2", "C", alone=True), size("corner", alone=True), size("corner 2", alone=True), place("corner", "corner 2", basic=True)
    assert sorted(re.sub(r"\d+@", "@", n) for n in scheme.add(*dowels)["added"]) == ["Datum@Simple Hole3(B)", "Datum@Simple Hole4(C)", "Diameter@Simple Hole3(6.6)", "Diameter@Simple Hole4(6.6)", "DistanceBetween@Simple Hole4(90)"]
    with pytest.raises(SwError, match="DimXpert has Hole Pattern1 still from what was removed, and would put the frame on all of its holes.*action='clear'"):
        scheme.add(turned("perpendicularity", "corner 2", "A"))
    remove(*(a.Name for a in scheme.annotations))
    assert scheme.GetFeatures() == []
    assert re.fullmatch(r"Perpendicularity\d+@Simple Hole4", scheme.add(datum("bottom", "A"), *dowels, turned("perpendicularity", "corner 2", "A"))["added"][-1])


def test_the_halves_of_a_bore(scheme):
    """A bore from a STEP file is two faces, and DimXpert takes each for a hole. Whichever is named, what is added goes on the one that is in the scheme and is checked against what that has."""
    scheme.add(datum("bottom", "A"), size("hole, other half"))
    out = scheme.add(position("hole", "A", material_condition="mmc"), place("left", "hole", basic=True))
    assert {n.partition("@")[2] for n in out["added"]} == {"Simple Hole9", "Simple Hole9(60)"}
    for what, says in ((size("hole"), "for that already"), (place("left", "hole", plus=0.1), r"has DistanceBetween\d@Simple Hole9\(60\) for that already"), (datum("hole", "B"), None)):
        if says is None:
            assert scheme.add(what)["added"][0].endswith("@Simple Hole9(B)")
            continue
        with pytest.raises(SwError, match=says):
            scheme.add(what)


def test_symbols_beside_the_scheme(scheme):
    """DimXpert does not go by a datum of add_datum, and a frame that is no part of the scheme is named when the datum it refers to goes."""
    scheme.beside = [symbol("Item 90", 2, "K"), symbol("Item 91", 6, "B", "K"), symbol("Item 92", 6, "K")]
    with pytest.raises(SwError, match="entry 1 .position.: K is on the model beside the scheme .*a datum with another letter .*add_geometric_tolerance"):
        scheme.add(position("hole", "K"))
    first, second = scheme.add(datum("bottom", "A"), datum("back", "B"))["added"]
    remove = lambda name: td.dimxpert(action="remove", remove=[name])
    assert "warning" not in remove(first) and re.search(r"^[^,]*\(Item 91\), on the model beside the scheme, refers to datum B still", remove(second)["warning"])


def test_limits_that_solidworks_takes_away(scheme, monkeypatch):
    """With the size of a tapped hole DimXpert gives the size made before it its usual limits. It gets its own back, also when nothing comes of the call, and when that fails it is named."""
    scheme.add(size("hole", upper=-0.02, lower=-0.041))
    limits = lambda: [(r["plus"], r["minus"]) for r in td.dimxpert(action="list")["annotations"]]
    assert len(scheme.add(size("tapped"))["added"]) == 1 and limits() == [(-0.02, -0.041), (0.127, -0.127)]
    td.dimxpert(action="remove", remove=[scheme.annotations[1].Name])
    with pytest.raises(SwError, match="there is no Width; the sizes are Diameter. Nothing was added"):
        scheme.add(size("tapped", sizes={"Width": {"plus": 1}}))
    assert limits() == [(-0.02, -0.041)]
    monkeypatch.setattr(td, "_dimxpert_set_tolerances", lambda doc, wanted: (_ for _ in ()).throw(SwError("SolidWorks rejected the tolerance.")))
    with pytest.raises(SwError, match=r"rejected the tolerance. Diameter1@Simple Hole1\(10\) came to other limits with it, which could not be put back: .*'upper': -0.02, 'lower': -0.041"):
        scheme.add(size("tapped"))


def test_general_tolerances(scheme):
    """Sizes and places without limits of their own get those of ISO 2768-1. The class stays in the options of the document, and they go back when nothing comes of it."""
    what = size("hole"), size("blind", sizes={"Depth": {"plus": 0.5, "minus": 0}}), place("left", "hole", basic=True), place("left", "blind"), {"kind": "angle", "from": "back", "to": "slant"}
    out = scheme.add(*what, general="fine")
    assert [(r["kind"], r.get("plus"), r.get("minus"), r.get("general")) for r in out["annotations"]] == [
        ("Diameter", 0.1, -0.1, True), ("Diameter", 0.1, -0.1, True), ("Depth", 0.5, 0, None), ("DistanceBetween", None, None, None), ("DistanceBetween", 0.15, -0.15, True), ("AngleBetween", 1.0, -1.0, True)]
    assert scheme.add(place("back", "blind"))["annotations"][-1]["plus"] == 0.1  # 20 mm, and the class is still in the options
    was = dict(scheme.options)
    rows = td.dimxpert(action="list")["annotations"]
    for entry, says in ((size("hole"), "for that already"), (size("corner", sizes={"Width": {"plus": 1}}), "there is no Width")):
        with pytest.raises(SwError, match=f"{says}.*Nothing was added"):
            scheme.add(entry, general="medium")
        assert scheme.options == was and td.dimxpert(action="list")["annotations"] == rows  # those with a general tolerance are in class f again
    scheme.options.refuses = ("swPartDimXpertSizeDepthTolType",)
    scheme.options["swPartDimXpertSizeDepthTolType"] = 1
    with pytest.raises(SwError, match="did not take general tolerances of class medium into the DimXpert options"):
        scheme.add(size("corner"), general="medium")
    assert scheme.options == {**was, "swPartDimXpertSizeDepthTolType": 1}


def test_all_or_nothing(scheme, monkeypatch):
    """What was put on before a failure is taken off again, and what was there stays."""
    scheme.takes = "ABC"
    for there in (0, 1):
        with pytest.raises(SwError, match=r"did not accept the datum letter N \(the symbol reads '.'\)\. Nothing was added"):
            scheme.add(datum("left", "B"), datum("back", "N"))
        assert len(scheme.annotations) == there
        if not there:
            scheme.add(datum("bottom", "A"))
    with pytest.raises(SwError, match="came out with 2 sizes.*'Diameter': {'plus': 0.1}, 'Depth': {'plus': 0.1}"):
        scheme.add(size("blind", plus=0.1))
    with pytest.raises(SwError, match="there is no Width; the sizes are Diameter, Depth"):
        scheme.add(size("blind", sizes={"Width": {"plus": 0.1}}))
    rows = td._dimxpert_annotations
    monkeypatch.setattr(td, "_dimxpert_annotations", lambda *a: [{k: v for k, v in r.items() if k != "lower"} for r in rows(*a)])
    with pytest.raises(SwError, match="the second segment reads back as None. Nothing was added"):
        scheme.add(position("hole", "A", composite={"tolerance": 0.05}))
    assert [a.kind for a in scheme.annotations] == ["Datum"]


def test_frames_that_do_not_stay(scheme):
    """DimXpert takes some frames out of the scheme when the part is rebuilt and leaves their symbols in the model. The answer says what they lack, and the symbols go."""
    scheme.add(datum("bottom", "A"), size("blind"))
    was, symbols = scheme.GetAnnotations(), scheme.symbols()
    upright = turned("perpendicularity", "hole", "A", diameter_zone=True, material_condition="mmc")
    for what, says in (([upright], r"A material condition goes by the size .*add {'kind': 'size', 'face': 'hole'} in the same call"),
                       ([datum("hole", "B"), position("blind", "A", "B(M)")], "entry 2 .position.: .* on a datum by that of the datum.*add the size of that hole or boss in"), ([turned("circular_runout", "hole", "A")], "refer to a datum that is a hole or a boss"),
                       ([turned("parallelism", "left", "A"), turned("circular_runout", "blind", "A"), turned("perpendicularity", "back", "A")], r"entry 2 \(circular_runout\): DimXpert took it out"),
                       ([turned("perpendicularity", "left", "A"), turned("perpendicularity", "left", "A")], r"entry 2 .perpendicularity.: the scheme has Perpendicularity\d*@Plane2 for that already")):
        with pytest.raises(SwError, match=f"{says}.*Nothing was added"):
            scheme.add(*what)
        assert scheme.GetAnnotations() == was and scheme.symbols() == symbols, "a frame that is in no scheme is in the model still"
    out = scheme.add(upright, size("hole"), datum("hole", "B"), turned("circular_runout", "blind", "B"), turned("angularity", "slant", "A"), turned("profile_surface", "slant", "A"))
    assert [(r["kind"], r["tolerance"]) for r in out["annotations"] if "tolerance" in r] == [("Perpendicularity", 0.05), ("CircularRunout", 0.05), ("Angularity", 0.05), ("SurfaceProfile", 0.05)]


def test_what_shows_as_nothing(scheme, monkeypatch):
    """An annotation that DimXpert made without a symbol cannot be deleted, and the answer names it."""
    scheme.add(size("blind"))
    monkeypatch.setattr(Put, "GetDisplayEntity", lambda self: None if self.kind == "Position" else self.shown)
    with pytest.raises(SwError, match=r"DimXpert made Position\d@Simple Hole1 of it, which shows as nothing in the model\. Position\d@Simple Hole1 could not be taken off again"):
        scheme.add(datum("bottom", "A"), position("hole", "A"))
    assert [a.kind for a in scheme.annotations] == ["Diameter", "Depth", "Position"]


@pytest.mark.parametrize("given, says", [
    ({"add": [size("hole")]}, "add goes with action='add', not with 'auto', which is the default and replaces the whole scheme"), ({"add": [size("hole")], "datums": ["left"]}, "add goes with"),
    ({"remove": ["Datum1"]}, "remove goes with action='remove'"), ({"configuration": "Default"}, "configuration goes with action='import_scheme'"),
    ({"action": "add", "add": [size("hole")], "values": {"position": 0.1}}, "values goes with action='auto', not with 'add'"), ({"action": "add", "add": [size("hole")], "tolerance": "plus_minus"}, "tolerance goes with"),
    ({"action": "set_tolerance", "general": "fine"}, "general goes with action='auto' or action='add', not with 'set_tolerance'"), ({"action": "clear", "path": "x.csv"}, "path goes with action='import_scheme' or action='export_list'")])
def test_what_an_action_would_not_go_by(scheme, given, says):
    """The scheme stays as it was: above all an entry to add without the action does not replace it by an automatic one."""
    scheme.add(datum("bottom", "A"))
    with pytest.raises(SwError, match=f"^{says}.*Nothing was changed"):
        td.dimxpert(**given)
    assert [a.Name for a in scheme.annotations] == ["Datum1@Plane1(A)"]


def test_single_ones_taken_off(scheme):
    """Sizes in one text go together, and a datum stays as long as a frame refers to it."""
    scheme.add(datum("bottom", "A"), size("blind"), size("hole"), position("hole", "A"))
    name = {(a.kind, a.on.Name): a.Name for a in scheme.annotations}
    remove = lambda *names: td.dimxpert(action="remove", remove=list(names))
    for names, says in (([], "Give remove"), (["Datum9"], r"No DimXpert annotation \['Datum9'\]"), ([name["Depth", "Simple Hole2"]], r"Diameter2@Simple Hole2\(8\) would go too"),
                        ([name["Datum", "Plane1"]], "Position5@Simple Hole1 refers to datum A")):
        with pytest.raises(SwError, match=says):
            remove(*names)
    assert len(scheme.annotations) == 5
    out = remove(name["Datum", "Plane1"], name["Position", "Simple Hole1"], name["Depth", "Simple Hole2"], name["Diameter", "Simple Hole2"])
    assert len(out["removed"]) == 4 and [r["name"] for r in out["annotations"]] == ["Diameter4@Simple Hole1(10)"] and "warning" not in out


def test_sizes_that_frames_go_by(scheme, monkeypatch):
    """A zone at MMC is not kept without the size of its hole, nor one to a datum at MMC without the size of that; one that is not at MMC is."""
    remove = lambda *names: td.dimxpert(action="remove", remove=list(names))
    scheme.add(datum("bottom", "A"), size("hole"), size("blind"), position("hole", "A", material_condition="mmc"), position("blind", "A"))
    _, hole, blind, depth, zone, plain = (a.Name for a in scheme.annotations)
    more = scheme.add(datum("hole", "B"), size("corner"), position("corner", "A", "B(M)"))["added"]
    with pytest.raises(SwError, match=r"Position\d@Hole Pattern1 has a material condition, which goes by Diameter2@Simple Hole1\(10\)"):
        remove(hole, zone)
    remove(*more)
    with pytest.raises(SwError, match=r"Position5@Simple Hole1 has a material condition, which goes by Diameter2@Simple Hole1\(10\).* Remove both"):
        remove(hole, blind, depth)
    out = remove(blind, depth)
    assert [r["name"] for r in out["annotations"]][-1] == plain and "warning" not in out
    with monkeypatch.context() as m:
        m.setattr(td.pmi, "_frame", lambda a: {})
        assert f"took {zone} out of the scheme too" in remove(hole)["warning"]


class Document:
    """A part of one or more configurations, each with a scheme, and the faces that a configuration has. As in SolidWorks an empty scheme that is taken over ends in a message box."""

    def __init__(self, app, path, faces, **schemes):
        self.app, self.path, self.faces, self.schemes, self.active, self.Extension = app, path, faces, schemes, next(iter(schemes)), self
        app.documents[path] = self

    ConfigurationManager = property(lambda self: SimpleNamespace(ActiveConfiguration=SimpleNamespace(Name=self.active)))
    scheme = property(lambda self: self.schemes[self.active])

    def GetPathName(self): return self.path
    def GetConfigurationNames(self): return tuple(self.schemes)
    def GetPersistReference3(self, face): return tuple(face.encode())
    def GetObjectByPersistReference3(self, reference): return (face, 0) if (face := reference.value.decode()) in self.faces[self.active] else (None, 1)
    def ForceRebuild3(self, top): return True

    def SaveAs3(self, path, *_):
        self.app.files[path] = self
        return True, 0, 0


class Files:
    """SolidWorks with the documents that are open and the files there are."""

    def __init__(self): self.documents, self.files, self.closed = {}, {}, []
    def IsSame(self, a, b): return int(a == b)
    def GetOpenDocumentByName(self, path): return self.documents.get(path)
    def GetConfigurationNames(self, path): return tuple(self.files[path].schemes)
    def CloseDoc(self, path): self.closed.append(path)

    def OpenDoc6(self, path, kind, options, configuration, *_):
        of = self.files[path] if path in self.files else self.files[Path(path).read_text()]
        opened = Document(self, path, of.faces, **of.schemes)
        opened.active = configuration
        return opened, 0, 0


@pytest.fixture
def two(scheme, monkeypatch, tmp_path):
    """The part that is open, V2 of it active, and a copy of it as a file: two.take(configuration, path) takes a scheme over."""
    app, file, block = Files(), tmp_path / "copy.sldprt", sorted(FACES)
    here = Document(app, str(tmp_path / "part.sldprt"), {"V2": block, "Default": block}, V2=Scheme(), Default=scheme)
    file.write_text(str(file))
    app.files[str(file)] = there = Document(app, str(file), {"Default": block}, Default=Scheme())
    del app.documents[str(file)]
    for of in (here, there):
        for s in of.schemes.values():
            s.ImportScheme = lambda path, configuration, s=s: s.take(app.documents[path].schemes[configuration].annotations) or pytest.fail("a message box: No features or annotations were imported")
    monkeypatch.setattr(SolidWorks, "app", app)
    monkeypatch.setattr(xpert.SW, "active", lambda kind: here)
    monkeypatch.setattr(xpert.SW, "activate", lambda doc: None)
    monkeypatch.setattr(xpert, "same_surface", lambda a, b: a == b and b not in here.moved)
    monkeypatch.setattr(td, "app", lambda: SimpleNamespace(path=lambda path, **_: tmp_path / path))
    monkeypatch.setattr(td, "known_as", lambda path: path)
    monkeypatch.setattr(td, "_dimxpert_part", lambda doc, create=True: doc.scheme)
    monkeypatch.setattr(td, "_datum_tags", lambda doc: doc.scheme.tags())
    for name in ("swDocPART", "swOpenDocOptions_Silent", "swOpenDocOptions_ReadOnly", "swSaveAsOptions_Silent", "swSaveAsOptions_Copy"):
        monkeypatch.setattr(xpert.SW._C, name, 1, raising=False)
    here.moved, here.there = [], there
    here.take = lambda configuration=None, path=None: td.dimxpert(action="import_scheme", configuration=configuration, path=path)
    return here


def test_a_scheme_taken_over(scheme, two):
    """From another configuration and from a file, by way of a copy that is closed again. Without a scheme there, with one here, or with faces that are not the same, SolidWorks is not asked."""
    for take, says in ((lambda: two.take("Default"), "Configuration Default of the part has no DimXpert scheme"), (two.take, "needs configuration.*taken into V2, which is active: Default of the part"),
                       (lambda: two.take("V2"), "needs configuration"), (lambda: two.take("V9"), "needs configuration"), (lambda: two.take(path="copy.sldprt"), "Configuration Default of copy.sldprt has no DimXpert scheme")):
        with pytest.raises(SwError, match=says):
            take()
    for of in (scheme, two.there.schemes["Default"]):
        of.put("Datum", of.features["Plane1"]), of.put("Diameter", of.features["Simple Hole1"], nominal=10.0)
    two.faces["V2"] = [f for f in FACES if f != "hole"]
    with pytest.raises(SwError, match=r"^Diameter\d@Simple Hole1\(10\): configuration V2 does not have the faces"):
        two.take("Default")
    two.faces["V2"], two.moved = sorted(FACES), ["bottom"]
    with pytest.raises(SwError, match=r"^Datum\d@Plane1\(A\): configuration V2 .* elsewhere or in another size"):
        two.take("Default")
    two.moved = []
    out = two.take("Default")
    assert (out["from"], out["into"], [r["kind"] for r in out["annotations"]]) == ("the part, configuration Default", "V2", ["Datum", "Diameter"]) and "warning" not in out
    with pytest.raises(SwError, match="V2 has a DimXpert scheme of its own"):
        two.take("Default")
    two.scheme.DeleteAllTolerances()
    two.scheme.beside = [symbol("Item 90", 2, "A")]
    with pytest.raises(SwError, match="Datum A of that scheme is on this model already, beside a scheme"):
        two.take(path="copy.sldprt")
    two.scheme.beside = []
    assert two.take(path="copy.sldprt")["from"] == "copy.sldprt, configuration Default"
    assert sorted(two.app.closed) == sorted(set(two.app.documents) - {two.path}) and not any(Path(p).exists() for p in two.app.closed)


def test_general_tolerances_of_a_scheme_taken_over(scheme, two):
    """The class is not taken over with the scheme: 10 mm have 0.2 in class m in the file and 0.1 in class f here, which is said, with the values of the file."""
    for of, limits in ((two.scheme, "fine"), (theirs := two.there.schemes["Default"], "medium")):
        of.options |= {"swPartDimXpertToleranceMethod": 1, "swPartDimXpertSizeDiameterTolType": 2, "swPartDimXpertGeneralToleranceClass": int(limits == "medium")}
    theirs.put("Diameter", theirs.features["Simple Hole1"], nominal=10.0)
    theirs.put("Diameter", theirs.features["Simple Hole2"], nominal=8.0).limits, theirs.all[-1].DimensionType = (0.05, 0), 10
    out = two.take(path="copy.sldprt")
    assert [(r["plus"], r["minus"]) for r in out["annotations"]] == [(0.1, -0.1), (0.05, 0)]
    assert re.search(r"^Diameter\d@Simple Hole1\(10\) came out with other values than in copy.sldprt, which has Diameter\d@Simple Hole1\(10\) \+0.2/-0.2\. ", out["warning"])
