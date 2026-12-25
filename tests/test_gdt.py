"""GD&T without SolidWorks: ISO 286 fits, names of annotation views, DimXpert values, frames as data."""

from __future__ import annotations

import contextlib
import math
import re
import weakref
from types import SimpleNamespace

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest
import pywintypes

from solidworks_mcp import callout, fits, pmi, tools_doc, tools_weldment, vtable
from solidworks_mcp import tools_drawing as td
from solidworks_mcp.errors import SwError

# class, sizes it was looked up at, lower and upper deviation in micrometres: ISO 286-2:1988 (tables 9, 17 and 28 read
# in the standard, the others in the copy of its tables that SolidWorks has)
PUBLISHED = """
A11 3.5 6 270 345 | B9 31 40 170 232 | C11 18.5 30 110 240 | CD8 7 10 56 78 | D9 51 80 100 174 | D10 19 30 65 149 | E8 31 50 50 89
E8 501 630 145 255 | EF6 3.5 6 14 22 | F7 19 30 20 41 | F8 251 315 56 137 | FG7 7 10 8 23 | G7 19 30 7 28 | G6 401 500 20 60
H7 18.001 30 0 21 | H7 6.001 10 0 15 | H8 51 80 0 46 | H11 3.5 6 0 75 | H1 401 500 0 8 | H18 3.5 6 0 1800 | JS9 19 30 -26 26 | JS5 7 10 -3 3
J6 1 3 -4 2 | J7 19 30 -9 12 | J8 401 500 -31 66 | K6 19 30 -11 2 | K7 31 50 -18 7 | K8 81 120 -38 16 | K9 1 3 -25 0
M3 3.5 6 -5.5 -3 | M4 19 30 -12 -6 | M5 401 500 -43 -16 | M6 251 315 -41 -9 | M7 51 80 -30 0 | M8 7 10 -21 1 | M9 31 50 -71 -9 | M8 501 630 -136 -26
N6 121 180 -45 -20 | N7 19 30 -28 -7 | N8 401 500 -103 -6 | N9 1.5 3 -29 -4 | N9 51 80 -74 0 | N9 2501 3150 -675 -135
P7 19 30 -35 -14 | P9 19 30 -74 -22 | P6 251 315 -79 -47 | R7 51 65 -60 -30 | R8 51 65 -87 -41 | R6 801 900 -266 -210 | S6 19 30 -44 -31 | S7 19 30 -48 -27
T7 25 30 -54 -33 | U7 19 24 -54 -33 | U8 451 500 -637 -540 | U7 2801 3150 -3410 -3200 | V6 15 18 -47 -36 | X7 11 14 -51 -33 | Y7 19 24 -76 -55
Z8 3.5 6 -53 -35 | ZA8 101 120 -454 -400 | ZB9 7 10 -103 -67 | ZC10 451 500 -2850 -2600
a9 2 3 -295 -270 | a11 3.5 6 -345 -270 | a13 316 355 -2090 -1200 | b8 251 280 -561 -480 | b12 19 30 -370 -160 | c8 51 65 -186 -140 | c12 1.5 3 -160 -60
cd8 7 10 -78 -56 | d9 51 80 -174 -100 | e7 121 180 -125 -85 | ef6 3.5 6 -22 -14 | f7 31 50 -50 -25 | f7 1001 1250 -203 -98 | f8 251 315 -137 -56 | fg7 7 10 -23 -8
g6 18.001 30 -20 -7 | g5 121 180 -32 -14 | h6 19 30 -13 0 | h9 251 315 -130 0 | js6 51 80 -9.5 9.5 | js7 19 30 -10.5 10.5
j5 19 30 -4 5 | j6 31 50 -5 11 | j7 401 500 -32 31 | j8 1 3 -6 8 | k6 19 30 2 15 | k5 51 80 2 15 | k8 19 30 0 33 | m6 31 50 9 25
n6 19 30 15 28 | n7 2501 3150 135 345 | p6 19 30 22 35 | p7 401 500 68 131 | r6 51 65 41 60 | r6 81 100 51 73
s3 3.5 6 19 21.5 | s4 11 18 28 33 | s6 66 80 59 78 | s8 66 80 59 105 | s7 2801 3150 1400 1610 | t6 25 30 41 54 | u6 19 24 41 54 | u8 451 500 540 637 | u7 2801 3150 3200 3410
v7 15 18 39 57 | x7 11 14 40 58 | y7 19 24 63 84 | z8 3.5 6 35 53 | za8 101 120 400 454 | zb9 7 10 67 103 | zc10 451 500 2600 2850
"""


def test_fit_limits_are_the_published_ones():
    rows = [r.split() for r in PUBLISHED.replace("\n", "|").split("|") if r.strip()]
    assert {r[0].rstrip("0123456789") for r in rows} == {f(c) for c in fits._LETTERS for f in (str.upper, str.lower)}  # every letter
    for cls, low, high, *um in rows:
        for size in (float(low), float(high)):  # just above the lower end of its range, and at the upper one
            assert fits.limits(cls, size, cls[0].isupper()) == pytest.approx([float(v) / 1000 for v in um], abs=1e-9), (cls, size)


def test_fit_tables_are_whole():
    """One number for every size range, tolerances that grow with grade and size, and the values of table 5 (IT01, IT0)."""
    assert all(len(r) in (13, 21) for r in fits._IT.values()) and len(fits._SIZES) == 21 and len(fits._FINE) == 41
    assert {len(r) for r in (*fits._BELOW.values(), *fits._ABOVE.values(), fits._K)} == {3, 25, 41}
    grades = list(fits._IT.values())
    assert all(a[i] < b[i] for a, b in zip(grades, grades[1:]) for i in range(len(a)))
    assert all(x <= y for r in (*grades, *fits._BELOW.values(), *fits._ABOVE.values()) for x, y in zip(r, r[1:]) if None not in (x, y))
    assert set(fits._SIZES) <= set(fits._FINE)
    assert fits.limits("H01", 500, True) == (0, 0.004) and fits.limits("h0", 10, False) == (-0.0006, 0)


@pytest.mark.parametrize("cls, size, hole", [
    ("T6", 24, True), ("t6", 10, False), ("v5", 14, False), ("y7", 18, False), ("a9", 1, False), ("B9", 0.5, True), ("H14", 1, True), ("N9", 1, True),
    ("K9", 4, True), ("j8", 4, False), ("a9", 501, False), ("z6", 501, False), ("H01", 501, True), ("P2", 20, True), ("H7", 3151, True), ("H7", 0, True)])
def test_classes_without_limits_at_a_size(cls, size, hole):
    assert fits.limits(cls, size, hole) is None


def test_fit_limits_at_a_size_read_from_a_model():
    assert fits.limits("H7", 50.0000000001, True) == (0, 0.025) and fits.limits("H7", 50.001, True) == (0, 0.03)


@pytest.mark.parametrize("text, hole", [(t, True) for t in ("H7", "JS9", "ZC11", "H01", "CD10", "J6")] + [(t, False) for t in ("g6", "js5", "zc7", "h18", "j5")])
def test_fit_classes_taken(text, hole):
    assert "".join(fits.parse(text, hole)) == text


@pytest.mark.parametrize("text, hole, says", [
    ("QQ9", True, "not an ISO 286 class"), ("H99", True, "not an ISO 286 class"), ("H19", True, "grade 01, 0 or 1 to 18"), ("I7", True, "not an ISO 286"),
    ("L6", True, "not an ISO 286"), ("O7", True, "not an ISO 286"), ("Q9", True, "not an ISO 286"), ("W7", True, "not an ISO 286"), ("7H", True, "not an ISO 286"),
    ("", True, "not an ISO 286"), ("H7/g6", True, "not an ISO 286"), ("H07", True, "not an ISO 286"), ("h7", True, "class for a shaft"),
    ("H7", False, "class for a hole"), ("Js7", True, "mixes"), ("J9", True, "grades 6 to 8"), ("j4", False, "grades 5 to 8")])
def test_fit_classes_refused(text, hole, says):
    with pytest.raises(SwError, match=says):
        fits.parse(text, hole)


def test_a_fit_described():
    assert fits.describe("H7", "g6", 20) == {"fit_limits_mm": {"hole": [0, 0.021], "shaft": [-0.02, -0.007], "clearance": [0.007, 0.041]}}
    assert fits.describe("H7", "s6", 60)["fit_limits_mm"]["clearance"] == [-0.072, -0.023]  # pressed
    out = fits.describe("T6", "h6", 10)
    assert "no limits for T6 at 10 mm" in out["warning"] and out["fit_limits_mm"] == {"shaft": [-0.009, 0]}
    assert list(fits.describe("QQ9", "", 10)) == ["warning"]  # one that is on a drawing already


def test_a_mistyped_fit_stops_the_call():
    with pytest.raises(SwError, match="D1: 'QQ9' is not an ISO 286 class"):
        td._tolerance_spec("D1", {"type": "fit", "hole": "QQ9"})
    with pytest.raises(SwError, match="D1: 'G6' is a class for a hole"):
        td._tolerance_spec("D1", {"type": "fit", "hole": "H7", "shaft": "G6"})


def feature(name, after=None):
    return SimpleNamespace(Name=name, GetNextFeature=lambda: after)


def test_names_for_annotation_views(monkeypatch):
    monkeypatch.setattr(td.SW, "cast", lambda obj, iface: obj)
    doc = SimpleNamespace(FirstFeature=lambda: feature("Comments", feature("Sketch1")))
    views = ["Unassigned Items", "*Front", "OP10"]
    assert td._free_view_name(doc, "  INSPECTION HOLES ", views) == "INSPECTION HOLES"
    for name, says in (("", "is a text"), (" ", "is a text"), ("A@B", "is a text"), ("A/B", "is a text"), ("A\nB", "is a text"),
                       ("op10", "already"), ("Sketch1", "already"), ("unassigned items", "already")):
        with pytest.raises(SwError, match=says):
            td._free_view_name(doc, name, views)
    names = ["Unassigned Items", "*Top", "*Top", "7"]
    assert td._which_view(names, "Unassigned Items") == 0 and td._which_view(names, 2) == 2 and td._which_view(names, "7") == 3
    for view, says in (("*Top", "give the index instead: 1 or 2"), ("*Left", "No annotation view"), (4, "No annotation view")):
        with pytest.raises(SwError, match=says):
            td._which_view(names, view)


def test_a_name_that_reads_otherwise_stops_the_naming(monkeypatch):
    """The names go through a function table; when an ordinary feature's name differs there, nothing is written."""
    monkeypatch.setattr(vtable.SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(vtable, "_read", lambda obj: "something else")
    monkeypatch.setattr(vtable, "_write", lambda obj, name: pytest.fail("written"))
    with pytest.raises(SwError, match="cannot be named"):
        vtable.rename(object(), "OP10", feature("Comments"))
    with pytest.raises(SwError, match="cannot be named"):
        vtable.names([object()], feature("Comments"))


def test_properties_through_the_table_of_methods(monkeypatch):
    """A text and a number written and read at the places the type library gives, on an object that Windows itself has."""
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    shell = "-1CF0-11D0-ADB9-00C04FD58A0B}"  # Windows Script Host: its type library, and the interface of a shortcut
    monkeypatch.setattr(vtable, "SLDWORKS_TLB", "{F935DC20" + shell)
    monkeypatch.setattr(vtable.SW, "_mod", SimpleNamespace(MajorVersion=1, MinorVersion=0, IWshShortcut=SimpleNamespace(CLSID=pywintypes.IID("{F935DC23" + shell))))
    link = win32com.client.dynamic.Dispatch("WScript.Shell").CreateShortcut("C:/nowhere/never saved.lnk")
    vtable._slots.cache_clear()
    try:
        face = vtable.Interface(link, "IWshShortcut")
        assert face.text("Description") == ""
        face.put("Description", "Prüfung Ø6,6")
        face.put("WindowStyle", 7)
        assert face.text("Description") == link.Description == "Prüfung Ø6,6" and face.integer("WindowStyle") == link.WindowStyle == 7
        with pytest.raises(SwError, match="has no IWshShortcut.FullName"):  # it can only be read
            face.put("FullName", "x")
    finally:
        vtable._slots.cache_clear()
        face = link = None
        pythoncom.CoUninitialize()



def test_methods_through_the_table(monkeypatch):
    """Whole numbers given to a method and read from it, on a table made of functions of our own, laid out as COM has it."""
    import ctypes

    held, long = {"rate": 16}, ctypes.c_long

    def put(this, rate, done):
        held["rate"], done[0] = rate, 1
        return 0 if rate else -2147024809  # E_INVALIDARG

    def get(this, rate):
        rate[0] = held["rate"]
        return 0

    functions = [ctypes.WINFUNCTYPE(long, ctypes.c_void_p, ctypes.POINTER(long))(get), ctypes.WINFUNCTYPE(long, ctypes.c_void_p, long, ctypes.POINTER(long))(put)]
    table = (ctypes.c_void_p * 2)(*(ctypes.cast(f, ctypes.c_void_p).value for f in functions))
    this = ctypes.c_void_p(ctypes.addressof(table))
    pointer = type("Pointer", (), {"__repr__": lambda self: f"<PyIDispatch at 0x1 with obj at 0x{ctypes.addressof(this):x}>"})()
    monkeypatch.setattr(vtable, "_slots", lambda iface: {("GetRate", 1): 0, ("SetRate", 1): ctypes.sizeof(ctypes.c_void_p)})
    monkeypatch.setattr(vtable.SW, "_module_for", lambda iface: SimpleNamespace(IRates=SimpleNamespace(CLSID=None)))
    rates = vtable.Interface(SimpleNamespace(QueryInterface=lambda iid, want: pointer), "IRates")
    assert rates.ask("GetRate") == 16 and rates.ask("SetRate", 40) == 1 and rates.ask("GetRate") == 40
    with pytest.raises(SwError, match="refused to call IRates.SetRate .0x80070057."):
        rates.ask("SetRate", 0)
    with pytest.raises(SwError, match="has no IRates.Rate"):
        rates.ask("Rate")


COMPOSITE = ("<GtolFrame><ToleranceSymbol>GTOL-POSI</ToleranceSymbol><ToleranceRangeInfo><PrimaryToleranceValue>0.508</PrimaryToleranceValue>"
             "<PrimaryRangeSymbol>phi</PrimaryRangeSymbol></ToleranceRangeInfo><MaterialCondition><MaximumMaterialCondition>true</MaximumMaterialCondition>"
             "</MaterialCondition><DatumCompartment><DatumDetail><DatumLetter>A</DatumLetter></DatumDetail></DatumCompartment></GtolFrame>")


def test_the_value_in_a_frame_and_nothing_else():
    new = td._with_value(COMPOSITE, "0.1")
    assert new == COMPOSITE.replace("0.508", "0.1") and td._with_value(new, ".0039") == COMPOSITE.replace("0.508", ".0039")


def test_an_unequal_zone_stands_after_the_tolerance():
    xml = td._with_unequal(COMPOSITE, "0.1")
    zone = "<OffsetZoneInfo><UnequallyDisposedProfile><OutsideDisposition>0.1</OutsideDisposition></UnequallyDisposedProfile></OffsetZoneInfo>"
    assert xml.replace(zone, "") == COMPOSITE and f"</ToleranceRangeInfo>{zone}<MaterialCondition>" in xml
    assert td._OUTSIDE.search(xml).group(1) == "0.1" and td._OUTSIDE.search(COMPOSITE) is None


@pytest.mark.parametrize("spec, kind, values", [
    ({"tolerance": 0.1}, "frame", {"tolerance": 0.1}), ({"tolerance": "0.1", "lower": 0.05}, "composite", {"tolerance": 0.1, "lower": 0.05}),
    ({"lower": 0.05}, "composite", {"lower": 0.05}), ({"plus": 0.1}, "dimension", {"plus": 0.1, "minus": -0.1}),
    ({"plus": 0.05, "minus": 0}, "dimension", {"plus": 0.05, "minus": 0}), ({"minus": -0.02}, "dimension", {"plus": 0, "minus": -0.02}),
    ({"upper": 0.015, "lower": 0.002}, "dimension", {"plus": 0.015, "minus": 0.002}), ({"upper": -0.02, "lower": -0.041}, "dimension", {"plus": -0.02, "minus": -0.041})])
def test_dimxpert_values(spec, kind, values):
    assert td._dimxpert_values("X", spec, kind) == values


@pytest.mark.parametrize("spec, kind, says", [
    ({"plus": 0.1}, "frame", "is a geometric tolerance and takes {'tolerance': 0.1} in mm, not plus"), ({"lower": 0.1}, "frame", "of one segment"),
    ({"tolerance": 0.1}, "dimension", "size or location dimension and takes {'plus'"), ({}, "frame", "above 0"), ({}, "dimension", "give plus"),
    *(({"tolerance": v}, "frame", "above 0") for v in (0, -1, "nan", "inf")), ({"tolerance": "abc"}, "frame", "are numbers"), ({"tolerance": None}, "frame", "are numbers"),
    ({"tolerance": 0.1, "lower": 0}, "composite", "above 0"), ({"plus": -0.1}, "dimension", "give plus"), ({"plus": "inf"}, "dimension", "give plus"),
    *((spec, "dimension", "{'upper': 0.015, 'lower': 0.002}") for spec in ({"plus": -0.02, "minus": -0.041}, {"upper": 0.1}, {"upper": 0.1, "minus": 0.1}, {"upper": 0.1, "lower": 0.2}))])
def test_dimxpert_values_refused(spec, kind, says):
    with pytest.raises(SwError) as e:
        td._dimxpert_values("X", spec, kind)
    assert says in str(e.value)


def test_values_for_a_scheme():
    assert td._scheme_values({"form": 0.03, "position": "0.1"}, "geometric") == {"form": 0.03, "position": 0.1}
    assert td._scheme_values(None, "plus_minus") == td._scheme_values({}, "plus_minus") == {}
    for values, kind, says in (({"flatness": 0.1}, "geometric", "values takes form"), ({"form": 0}, "geometric", "form is a number"), ({"form": "x"}, "geometric", "form is a number"),
                               ({"form": None}, "geometric", "form is a number"), ({"form": 0.1}, "plus_minus", "set_tolerance")):
        with pytest.raises(SwError, match=says):
            td._scheme_values(values, kind)


class Xpert:
    """A DimXpert size, location or angle: its values as DimXpert gives them, and the model dimensions it shows as. The location
    of a pattern has the limits that its spacing was made with (`pitch`) and its holes; as in SolidWorks the spacing itself is always 0."""

    DimensionType = 10  # plus and minus, without a nominal of its own; 8 when it has no tolerance

    def __init__(self, name, kind, nominal, plus, minus, shown=None, pitch=None, **members):
        self.Name, self.Type, self.nominal, self.tolerance, self.pitch = name, kind, nominal, (True, plus, minus), pitch
        self.dims = shown or []
        self.__dict__.update(members)

    def GetDisplayEntity(self): return self if self.dims else None
    def GetType(self): return 5
    def GetName(self): return self.Name
    def GetDimXpertName(self): return self.Name
    def GetSpecificAnnotation(self): return self
    def GetDimension2(self, i): return self.dims[0]
    def GetNominalValue(self): return self.nominal
    def GetPlusAndMinusTolerance(self, *_): return self.tolerance
    def GetUpperAndLowerLimit(self, *_): return getattr(self, "limits", (False, 0.0, 0.0))
    def GetNominalValueIntraFeature(self): return 0.0
    def GetPlusAndMinusToleranceIntraFeature(self, *_): return True, *self.pitch
    def GetUpperAndLowerLimitIntraFeature(self, *_): return True, 0.0, 0.0
    def GetDirectionVector(self, *_): return True, *self.way


ANGULAR = 3


def shown(value, kind=ANGULAR):
    return SimpleNamespace(GetType=lambda: kind, SystemValue=value)


def model(*annotations):
    """The part: each of its dimensions as an annotation that has the name of what it shows."""
    found = [SimpleNamespace(GetType=lambda: 5, GetDimXpertName=lambda a=a: a.Name, GetSpecificAnnotation=lambda dim=dim: SimpleNamespace(GetDimension2=lambda i: dim))
             for a in annotations for dim in a.dims]
    return SimpleNamespace(ForceRebuild3=lambda top: True, Extension=SimpleNamespace(GetAnnotations=lambda: found))


def carries(a, scale=1000):
    """All the dimensions that show an annotation have one tolerance, which DimXpert takes over for it but not for a spacing."""
    tol = SimpleNamespace(Type=0, GetMinValue=lambda: a.tolerance[2] / scale, GetMaxValue=lambda: a.tolerance[1] / scale,
                          SetValues=lambda low, high: setattr(a, "tolerance", (True, high * scale, low * scale)) or True)
    for dim in a.dims:
        dim.Tolerance = tol
    return a


def round_face(x, z, kind="Cylinder", axis=(0.0, 1.0, 0.0)):
    """A wall around an axis through x and z (mm), somewhere along it, as ISurface gives it in metres."""
    params = (x / 1000, 0.123, z / 1000, *axis, 0.003)
    surface = SimpleNamespace(IsCylinder=lambda: kind == "Cylinder", IsCone=lambda: kind == "Cone", CylinderParams=params, ConeParams=(*params, 0.7))
    return SimpleNamespace(GetSurface=lambda: surface)


def pattern(*holes):
    """A DimXpert pattern of openings, each given by its faces."""
    return SimpleNamespace(Name="Hole Pattern2", GetSubFeatures=lambda: tuple(SimpleNamespace(GetFaces=lambda faces=faces: tuple(faces)) for faces in holes))


@pytest.fixture
def xpert(monkeypatch):
    """A DimXpert scheme on an inch part, whose lengths DimXpert gives in mm all the same (seen: 20.0 and +/-0.127 for a block 0.79
    in high): xpert(annotation, ...) makes them its annotations and returns what dimxpert uses."""
    kinds = ("DistanceBetween", "CompositeDistanceBetween", "Diameter", "Depth", "CounterBore", "CounterSinkDiameter", "ChamferDimension", "Length", "Width", *td._XPERT_ANGLES)
    consts = {f"swDimXpertDimTol_{k}": 100 + i for i, k in enumerate(kinds)}
    monkeypatch.setattr(td.SW, "_C", SimpleNamespace(**consts, swDimXpertChamferDimensionType_Angle=1, swDimXpertDimTolType_BlockTolerance=1, swDimXpertDimTolType_BlockToleranceNoNominal=2, swDimXpertDimTolType_NoTolerance=8, swTolBASIC=1, swDisplayDimension=5, swGTol=6, swTolSYMMETRIC=4, swTolBILAT=2, swTolGeneral=11, swTolBLOCK=10,
                                                     swDimensionParamTypeDoubleAngular=ANGULAR, swDimXpertMCM_MMC=2, swDimXpertMCM_LMC=1))
    monkeypatch.setattr(td.SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(td.SW, "cast_all", lambda objects, iface: list(objects), raising=False)

    def implements(obj, iface):
        if iface == "IDimXpertCompositeDistanceBetweenDimTol":
            return obj if obj.pitch else None
        return obj if iface in ("IAnnotation", "IDimXpertDimensionTolerance") else None

    monkeypatch.setattr(td.SW, "try_cast", implements)
    monkeypatch.setattr(td, "_length_unit", lambda doc: (25.4, "in"))

    def scheme(*annotations):
        for a in annotations:
            a.Type = consts[f"swDimXpertDimTol_{a.Type}"]
        return SimpleNamespace(GetAnnotations=lambda: annotations)

    return scheme


@pytest.mark.parametrize("degree", [math.radians(1), 1.0], ids=["radians", "degrees"])
def test_dimxpert_angles_are_degrees(xpert, degree):
    """An angle is known by the type of its annotation, not by its name, and comes out in degrees: from radians, as DimXpert was
    seen to give it, or as the angle shows that it is. One in the text of a hole or a chamfer is shown as a length."""
    one = math.radians(1)
    part = xpert(
        Xpert("CounterSinkAngle1@CSK Hole1(82)", "CounterSinkAngle", 82 * one, one, -one, [shown(0.006, 0)]),
        Xpert("AngleBetween1@Plane7(45)", "AngleBetween", 45 * degree, 0.5 * degree, 0, [shown(math.radians(135))]),  # the other angle is shown
        Xpert("ChamferAngle1@Chamfer1(45)", "ChamferDimension", 45 * one, one, -one, [shown(0.0, 0)], ChamferType=1),
        Xpert("ChamferDepth1@Chamfer1(0.04)", "ChamferDimension", 1.0, 0.254, -0.254, [shown(0.0, 0)], ChamferType=2),
        Xpert("CounterSinkDiameter1@CSK Hole1(0.5)", "Diameter", 12.7, 0.254, 0.0, [shown(0.0127, 0)]))
    rows = pmi.characteristics(td._dimxpert_annotations(model(), part), {})
    assert [(r[1], *r[4:8]) for r in rows] == [
        ("CSK Hole1", 82.0, 81.0, 83.0, "deg"), ("Plane7", 45.0, 45.0, 45.5, "deg"), ("Chamfer1", 45.0, 44.0, 46.0, "deg"),
        ("Chamfer1", 1.0, 0.746, 1.254, "mm"), ("CSK Hole1", 12.7, 12.7, 12.954, "mm")]


def test_dimxpert_angles_that_nothing_shows_are_taken_for_radians(xpert):
    def fails():
        raise pywintypes.com_error(-2147467259, "", None, None)

    a, b, c = (Xpert(f"ConeAngle{v}@Cone1({v})", "ConeAngle", math.radians(v), 0.0, 0.0, dims) for v, dims in ((30, None), (1, [shown(0.0)]), (60, [shown(0.0)])))
    c.GetDisplayEntity = fails
    assert [r["nominal"] for r in td._dimxpert_annotations(model(), xpert(a, b, c))] == [30, 1, 60]


def test_general_tolerances_are_read_from_their_limits(xpert):
    """As SolidWorks 2026 gives them for ISO 2768-1, class fine: the limits go by the size, while plus and minus are still those that the options have for the kind."""
    part = xpert(Xpert("DistanceBetween9@Plane34(120)", "DistanceBetween", 120.0, 0.3, 0.2, DimensionType=2, limits=(True, 120.15, 119.85)),
                 Xpert("Diameter9@Simple Hole9(10)", "Diameter", 10.0, 0.1, -0.127, DimensionType=2, limits=(True, 10.1, 9.9)),
                 Xpert("AngleBetween9@Plane36(150)", "AngleBetween", math.radians(150), 0.00873, -0.00873, [shown(math.radians(150))], DimensionType=2, limits=(True, math.radians(151), math.radians(149))),
                 Xpert("Diameter1@Boss1(16)", "Diameter", 16.0, 0.1, -0.1, limits=(True, 16.1, 15.9)))
    rows = td._dimxpert_annotations(model(), part)
    assert [(r["plus"], r["minus"], r.get("general")) for r in rows] == [(0.15, -0.15, True), (0.1, -0.1, True), (1.0, -1.0, True), (0.1, -0.1, None)]
    assert [(r[2], *r[5:7]) for r in pmi.characteristics(rows, {})][1:] == [("Diameter (general tolerance)", 9.9, 10.1), ("Angle between (general tolerance)", 149.0, 151.0), ("Diameter", 15.9, 16.1)]


def test_a_scheme_takes_the_general_tolerances(xpert, monkeypatch):
    """An automatic scheme has limits of its own on most sizes. All that a dimension shows are turned to the general tolerance, and the width that none shows is named.
    DimXpert gives the distance to a pattern, 15, the 0.5 of class c, and nothing right for the spacing: 50 has 0.8 in that class."""

    class Made(Xpert):
        DimensionType = property(lambda self: 2 if self.dims and self.dims[0].Tolerance.Type == 11 else 10)

    holes = pattern(*([round_face(x, z)] for x in (15, 65) for z in (-15, -30)))
    bore, width = Made("Diameter1@Boss1(16)", "Diameter", 16.0, 0.127, -0.127, [shown(0.016, 0)], limits=(True, 16.5, 15.5)), Made("Width1@Slot1(6)", "Width", 6.0, 0.127, -0.127)
    row = Made("DistanceBetween2@Hole Pattern2(15)", "CompositeDistanceBetween", 15.0, 0.2, -0.2, [shown(0.015, 0), shown(0.05, 0)], pitch=(0.2, -0.2), Feature=holes, way=(1, 0, 0), limits=(True, 15.5, 14.5))
    part, doc = xpert(carries(bore), width, carries(row)), model(bore, width, row)
    monkeypatch.setattr(td, "_dimxpert_part", lambda doc: part)
    assert td._take_general(doc) == ["Width1@Slot1(6)"]
    rows = td._dimxpert_annotations(doc, part)
    assert [(r["plus"], r["minus"], r.get("general")) for r in rows] == [(0.5, -0.5, True), (0.127, -0.127, None), (0.5, -0.5, True)]
    assert rows[2]["spacing"] == {"nominal": 50.0, "plus": 0.8, "minus": -0.8, "general": True}
    for limits, dim in (((True, 15.4, 14.6), 11), (row.limits, 10)):  # no class has 0.4 there, and block tolerances do not go by the length
        row.limits, row.dims[1].Tolerance.Type = limits, dim
        assert td._dimxpert_annotations(doc, part)[2]["spacing"] == {"nominal": 50.0, "general": True}


def test_the_spacing_of_a_pattern_and_limits_of_size(xpert, monkeypatch, tmp_path):
    """Two rows for a pattern in one direction: the distance to it and the spacing in it, which is as large as the distance here
    and has no limits there; limits that DimXpert gives as two sizes only; and what has none is named. A spacing that no dimension
    shows has the limits DimXpert gives."""
    holes = pattern(*([round_face(x, z)] for x in (15, 65) for z in (-15, -30)))
    part = xpert(
        Xpert("DistanceBetween7@Hole Pattern2(15)", "CompositeDistanceBetween", 15, 0.25, -0.25, pitch=(0.05, -0.05), Feature=holes, way=(1, 0, 0)),
        Xpert("DistanceBetween8@Hole Pattern2(15)", "CompositeDistanceBetween", 15, 0.25, -0.25, pitch=(0, 0), Feature=holes, way=(0, 0, -1)),
        Xpert("Diameter1@Hole Pattern2(6.6)", "Diameter", 6.6, 0, 0, limits=(True, 6.7, 6.55)),
        Xpert("Diameter2@Boss1(30)", "Diameter", 30, 0, 0))
    listed = td._dimxpert_annotations(model(), part)
    assert listed[0] == {"name": "DistanceBetween7@Hole Pattern2(15)", "kind": "DistanceBetween", "nominal": 15.0, "plus": 0.25, "minus": -0.25, "unit": "mm",
                         "spacing": {"nominal": 50.0, "plus": 0.05, "minus": -0.05}}
    monkeypatch.setattr(pmi, "annotations", lambda doc: [])
    monkeypatch.setattr(pmi, "_frame", lambda a: {"from": "Plane4"} if a.pitch else {})
    out = pmi.write_list(SimpleNamespace(), part, listed, tmp_path / "c.csv", "")
    assert [[r.get(k) for k in ("feature", "type", "nominal", "lower", "upper")] for r in out["rows"]] == [
        ["Plane4 to Hole Pattern2", "Distance between", 15.0, 14.75, 15.25], ["Hole Pattern2", "Distance between, spacing in the direction of No. 1", 50.0, 49.95, 50.05],
        ["Plane4 to Hole Pattern2", "Distance between", 15.0, 14.75, 15.25], ["Hole Pattern2", "Distance between, spacing in the direction of No. 3", 15.0, None, None],
        ["Hole Pattern2", "Diameter", 6.6, 6.55, 6.7], ["Boss1", "Diameter", 30.0, None, None]]
    assert out["without_limits"] == ["DistanceBetween8@Hole Pattern2(15)", "Diameter2@Boss1(30)"]


def test_spacings_that_differ_and_openings_of_other_shapes(xpert, monkeypatch, tmp_path):
    """Six holes on a circle of 30 have steps of 7.5 and 15 across; three in one line have none; the place of a slot is the middle
    of its two ends, that of a countersunk hole its axis; and square openings, which have no axis, are named without a value."""
    ring = pattern(*([round_face(40 + 15 * math.cos(math.radians(60 * i)), -25 + 15 * math.sin(math.radians(60 * i)))] for i in range(6)))
    line = pattern(*([round_face(x, -25, "Cone"), round_face(x, -25)] for x in (15, 35, 55)))
    flat = SimpleNamespace(GetSurface=lambda: SimpleNamespace(IsCylinder=lambda: False, IsCone=lambda: False))
    slots = pattern(*([round_face(x, -25), flat, round_face(x + 8, -25), flat] for x in (50, 20)))
    square = pattern(*([round_face(x, 0, axis=(1.0, 0.0, 0.0))] for x in (10, 20)))  # its rounded edges run in the direction asked for
    rows = [Xpert(f"DistanceBetween{i}@Hole Pattern2(1)", "CompositeDistanceBetween", 1, 0.2, -0.2, pitch=(0.2, -0.2), Feature=f, way=way)
            for i, (f, way) in enumerate([(ring, (1, 0, 0)), (ring, (0, 0, -1)), (line, (1, 0, 0)), (line, (0, 0, -1)), (slots, (1, 0, 0)), (square, (1, 0, 0))])]
    part = xpert(*rows)
    listed = td._dimxpert_annotations(model(), part)
    assert [r["spacing"]["nominal"] if "spacing" in r else "-" for r in listed] == [[7.5, 15.0], 12.9904, 20.0, "-", 30.0, None]
    monkeypatch.setattr(pmi, "annotations", lambda doc: [])
    monkeypatch.setattr(pmi, "_frame", lambda a: {})
    out = pmi.write_list(SimpleNamespace(), part, listed, tmp_path / "c.csv", "")
    spaced = [(r.get("nominal"), r.get("lower"), r.get("upper"), r["type"][-1]) for r in out["rows"] if "spacing" in r["type"]]
    assert spaced == [(7.5, 7.3, 7.7, "1"), (15.0, 14.8, 15.2, "1"), (12.9904, 12.7904, 13.1904, "4"), (20.0, 19.8, 20.2, "6"), (30.0, 29.8, 30.2, "9"), (None, None, None, "1")]
    assert out["without_values"] == [rows[-1].Name] and "without_limits" not in out


def test_the_origin_of_a_location(monkeypatch):
    """What a distance or an angle is measured from, also that of a hole pattern, which has an interface of its own."""
    monkeypatch.setattr(td.SW, "_C", SimpleNamespace(swDimXpertMCM_MMC=2, swDimXpertMCM_LMC=1))
    monkeypatch.setattr(td.SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(td.SW, "try_cast", lambda obj, iface: obj if iface == f"IDimXpert{obj.has}DimTol" else None)
    plane = SimpleNamespace(Name="Plane4")
    for a in (SimpleNamespace(has="DistanceBetween", GetOriginFeature=lambda feature, usage: (True, plane, 1)), SimpleNamespace(has="CompositeDistanceBetween", GetOriginFeature=lambda feature, usage: (True, plane, 1)),
              SimpleNamespace(has="AngleBetween", OriginFeature=plane)):
        assert pmi._frame(a) == {"from": "Plane4"}
    assert pmi._frame(SimpleNamespace(has="AngleBetween", OriginFeature=None)) == {} == pmi._frame(SimpleNamespace(has="Diameter"))


def test_the_tolerance_of_an_angle_and_of_a_pattern(xpert, monkeypatch):
    """Set in degrees, or on the distance to a pattern, which SolidWorks shows on the spacing within the pattern too."""
    sink = carries(Xpert("CounterSinkAngle1@CSK Hole1(82)", "CounterSinkAngle", math.radians(82), 0.01, -0.01, [shown(0.006, 0)]), 1.0)
    row = carries(Xpert("DistanceBetween7@Hole Pattern2(15)", "CompositeDistanceBetween", 15, 0.254, -0.254, [shown(0.015, 0), shown(0.05, 0)], pitch=(0.254, -0.254),
                        Feature=pattern([round_face(15, 0)], [round_face(65, 0)]), way=(1, 0, 0)))
    part, doc = xpert(sink, row), model(sink, row)
    monkeypatch.setattr(td, "_dimxpert_part", lambda doc: part)
    out = td._dimxpert_set_tolerances(doc, {sink.Name: {"plus": 2, "minus": 0}})
    assert [(a["plus"], a["minus"]) for a in out["annotations"]] == [(2.0, 0.0), (0.254, -0.254)] and "note" not in out
    out = td._dimxpert_set_tolerances(doc, {row.Name: {"plus": 0.1}})
    assert out["annotations"][1]["spacing"] == {"nominal": 50.0, "plus": 0.1, "minus": -0.1} and out["annotations"][1]["plus"] == 0.1 and "has the same tolerance now" in out["note"]


def test_the_limits_of_a_spacing(xpert):
    """A tolerance made symmetric keeps the lower limit of the one before, which is not on the sheet; DimXpert has the location right. The
    model is gone through once for all patterns."""
    rows = [carries(Xpert(f"DistanceBetween{i}@Hole Pattern{i}(15)", "CompositeDistanceBetween", 15, 0.4, -0.3, [shown(0.015, 0), shown(0.05, 0)], pitch=(0.2, -0.2),
                          Feature=pattern([round_face(15, 0)], [round_face(65, 0)]), way=(1, 0, 0))) for i in (4, 5)]
    doc, looks = model(*rows), []
    found, doc.Extension.GetAnnotations = doc.Extension.GetAnnotations(), lambda: looks.append(1) or found
    rows[0].dims[0].Tolerance.Type = 4
    assert [(r["spacing"]["plus"], r["spacing"]["minus"]) for r in td._dimxpert_annotations(doc, xpert(*rows))] == [(0.4, -0.4), (0.4, -0.3)] and len(looks) == 1


def test_a_change_that_waits_for_a_rebuild(xpert, monkeypatch):
    """A dimension that got a tolerance outside this tool is taken over with the next rebuild: no reason to refuse another one."""
    bore, wall = (carries(Xpert(n, "Diameter", v, 0.127, -0.127, [shown(v / 1000, 0)])) for n, v in (("Diameter1@Hole1(6)", 6), ("Diameter2@Boss1(20)", 20)))
    part, doc = xpert(bore, wall), model(bore, wall)
    monkeypatch.setattr(td, "_dimxpert_part", lambda doc: part)
    doc.ForceRebuild3 = lambda top: setattr(wall, "tolerance", (True, 0.02, 0.0))
    rows = td._dimxpert_set_tolerances(doc, {bore.Name: {"plus": 0.05}})["annotations"]
    assert [(r["plus"], r["minus"]) for r in rows] == [(0.05, -0.05), (0.02, 0.0)]


@pytest.mark.parametrize("now, given", [((0.028, 0.007), {"upper": 0.03, "lower": 0.007}), ((-0.02, -0.041), {"upper": -0.02, "lower": -0.05})], ids=["G7", "f7"])
def test_limits_on_one_side_of_the_size(xpert, monkeypatch, now, given):
    """G7 and f7 on 20: plus and minus cannot say them, and moved the lower limit to the other side without a word."""
    bore = carries(Xpert("Diameter1@Boss1(20)", "Diameter", 20, *now, [shown(0.02, 0)]))
    part, doc = xpert(bore), model(bore)
    monkeypatch.setattr(td, "_dimxpert_part", lambda doc: part)
    for spec in ({"plus": 0.03, "minus": 0.007}, {"plus": 0.03}):
        with pytest.raises(SwError, match="both limits on one side.* as upper and lower"):
            td._dimxpert_set_tolerances(doc, {bore.Name: spec})
    row = td._dimxpert_set_tolerances(doc, {bore.Name: given})["annotations"][0]
    assert (row["plus"], row["minus"]) == (given["upper"], given["lower"]) and bore.tolerance[1:] == pytest.approx((given["upper"], given["lower"]))


def test_repeats_of_a_location_are_in_the_list(xpert, monkeypatch, tmp_path):
    """The dimensions that repeat a location or show the spacing are not placed one by one, nor is the radius of a slot, which has no
    name; one of another scheme is."""
    row = Xpert("DistanceBetween4@Hole Pattern1(15)", "CompositeDistanceBetween", 15, 0.2, -0.2, [shown(0.015, 0)], pitch=(0.2, -0.2),
                Feature=pattern([round_face(15, 0)], [round_face(65, 0)]), way=(1, 0, 0))
    row.GetName = lambda: "TXD5"
    on_model = [SimpleNamespace(GetName=lambda n=n: n, **({"GetDimXpertName": lambda of=of: of, "IsDimXpert": lambda n=n: n[0] == "T"} if of is not None else {})) for n, of in (
        ("TXD5", row.Name), ("TXD6", row.Name), ("TXD8", row.Name), ("TXD9", "Diameter1@Boss1(30)"), ("TXD10", ""), ("RD1", ""), ("DetailItem1", None))]
    part = xpert(row)
    monkeypatch.setattr(pmi, "annotations", lambda doc: on_model)
    monkeypatch.setattr(pmi, "_frame", lambda a: {})
    assert pmi.write_list(None, part, [{"name": row.Name, "kind": "DistanceBetween", "nominal": 15.0, "unit": "mm"}], tmp_path / "c.csv", "")["not_listed"] == ["TXD9", "RD1", "DetailItem1"]


class InText(callout.Size):
    """A size in the text of a hole, whose tolerance DimXpert takes over for the annotation it belongs to (lengths in metres)."""

    error = SwError

    def __init__(self, size, value, what, angle=False, takes=99):
        self.size, self.value, self.what, self.angle, self.kind, self.scale, self.takes = size, value, what, angle, 4, 1 if angle else 1000, takes

    def tolerance(self): return self.kind, self.size.tolerance[2] / self.scale, self.size.tolerance[1] / self.scale, "", ""

    def set_tolerance(self, kind, limits, fits):
        self.takes -= 1
        if self.takes < 0:
            raise self.error("SolidWorks refused to set ICalloutVariable.ToleranceType (0x80010105).")
        self.kind, self.size.tolerance = kind, (True, limits[1] * self.scale, limits[0] * self.scale)


@pytest.fixture
def countersink(xpert, monkeypatch):
    """The sizes of a countersink as SolidWorks 2026 has them: one dimension with the tolerance of the angle, which it names, in
    radians though it is a length; and in the text the bore, the head and the angle. The bore is as deep as it is wide here."""
    angle, head, depth, bore = sizes = [Xpert(name, kind, nominal, t, -t, [shown(0.006, 0)]) for name, kind, nominal, t in (
        ("CounterSinkAngle1@CounterSink1(82°)", "CounterSinkAngle", math.radians(82), math.radians(1)),
        ("CounterSinkDiameter1@CounterSink1(12)", "CounterSinkDiameter", 12.0, 0.127), ("Depth1@CounterSink1(6)", "Depth", 6.0, 0.127), ("Diameter1@CounterSink1(6)", "Diameter", 6.0, 0.127))]
    head.GetDisplayEntity = depth.GetDisplayEntity = bore.GetDisplayEntity = lambda: angle
    in_text = InText(angle, math.radians(82), 6, angle=True)

    class Tolerance:  # that of the one dimension
        Type = 4

        def GetMinValue(self): return in_text.tolerance()[1]
        def GetMaxValue(self): return in_text.tolerance()[2]
        def SetValues(self, low, high): return in_text.set_tolerance(self.Type, (low, high), None) or True

    angle.dims[0].Tolerance = Tolerance()
    text = [InText(bore, 0.006, 1), InText(depth, 0.006, 2), InText(head, 0.012 + 1e-17, 5), in_text]
    monkeypatch.setattr(callout, "sizes", lambda dd: text)
    part = xpert(*sizes)
    monkeypatch.setattr(td, "_dimxpert_part", lambda doc: part)
    return sizes, text


@pytest.mark.parametrize("error", [SwError, OSError])
def test_a_tolerance_on_each_of_the_sizes_that_share_a_text(countersink, error):
    (angle, head, depth, bore), text = countersink
    doc = SimpleNamespace(ForceRebuild3=lambda top: True)
    out = td._dimxpert_set_tolerances(doc, {bore.Name: {"plus": 0.1, "minus": 0}, angle.Name: {"plus": 2, "minus": 0.5}, depth.Name: {"plus": 0.4}, head.Name: {"plus": 0.3, "minus": 0.2}})
    assert [(a["plus"], a["minus"]) for a in out["annotations"]] == [(2, -0.5), (0.3, -0.2), (0.4, -0.4), (0.1, 0)]
    was = [a.tolerance for a in (angle, head, depth, bore)]
    text[2].takes, text[2].error = 0, error  # one that is refused is named, and the others go back
    with pytest.raises(SwError, match=r"refused to set.* CounterSinkDiameter1@CounterSink1\(12\) could not be put back"):
        td._dimxpert_set_tolerances(doc, {bore.Name: {"plus": 1}, angle.Name: {"plus": 1}, head.Name: {"plus": 1}})
    assert [a.tolerance for a in (angle, head, depth, bore)] == [(True, pytest.approx(w[1]), pytest.approx(w[2])) for w in was]
    del text[0]
    with pytest.raises(SwError, match="CounterSinkDiameter9 has no dimension in the model"):
        head.Name, head.nominal = "CounterSinkDiameter9", 13.0
        td._dimxpert_set_tolerances(doc, {head.Name: {"plus": 1}})


def test_sizes_of_one_value_in_a_text(countersink):
    """A countersink 12 wide in a hole 12 deep: SolidWorks lists the bore, the depth, the head and the angle. Each takes its own."""
    (angle, head, depth, bore), text = countersink
    depth.nominal, text[1].value = 12.0, 0.012
    doc = SimpleNamespace(ForceRebuild3=lambda top: True)
    td._dimxpert_set_tolerances(doc, {head.Name: {"plus": 0.3, "minus": 0}})
    td._dimxpert_set_tolerances(doc, {depth.Name: {"plus": 0.5}})
    assert head.tolerance[1:] == pytest.approx((0.3, 0)) and depth.tolerance[1:] == pytest.approx((0.5, -0.5)) and bore.tolerance[1:] == (0.127, -0.127)
    text[1].what = text[2].what = 99  # numbers this server does not know: no size that was not asked for changes
    with pytest.raises(SwError, match=r"SolidWorks changed CounterSinkDiameter1@CounterSink1\(12\) with Depth1"):
        td._dimxpert_set_tolerances(doc, {depth.Name: {"plus": 0.5}})
    assert head.tolerance[1:] == pytest.approx((0.3, 0))


def test_a_chamfer_with_two_equal_lengths(xpert, monkeypatch):
    """2 x 2: the dimension is that of the first, so the second is the other size in the text."""
    first, second = (Xpert(f"ChamferDepth{i}@Chamfer1(2)", "ChamferDimension", 2.0, 0.5, -0.5, [shown(0.0, 0)], ChamferType=2) for i in (3, 4))
    second.GetDisplayEntity = lambda: carries(first)
    monkeypatch.setattr(callout, "sizes", lambda dd: [InText(first, 0.002, 15), InText(second, 0.002, 16)])
    part = xpert(first, second)
    monkeypatch.setattr(td, "_dimxpert_part", lambda doc: part)
    rows = td._dimxpert_set_tolerances(model(), {second.Name: {"plus": 0.1}, first.Name: {"plus": 0.2, "minus": 0}})["annotations"]
    assert [(r["plus"], r["minus"]) for r in rows] == [(0.2, 0), (0.1, -0.1)]


def test_the_depth_of_a_counterbored_hole(xpert, monkeypatch):
    """As in SolidWorks 2026: DimXpert gives the hole under a counterbore the tolerance of the counterbore's depth, while the text and
    the drawing have its own. Holes of two depths in one pattern have the depth 0 there, which is no size to inspect."""
    head = Xpert("CounterBore1@CounterBore1(10)", "CounterBore", 10.0, 0.127, -0.127, [shown(0.01, 0)])
    sunk, deep = (Xpert(f"Depth{i}@CounterBore1({v})", "Depth", v, 0.127, -0.127, [shown(0.01, 0)]) for i, v in ((3, 4.0), (4, 10.0)))
    sunk.GetDisplayEntity = deep.GetDisplayEntity = lambda: head
    own = SimpleNamespace(tolerance=(True, 0.127, -0.127))
    deep.GetPlusAndMinusTolerance = lambda *_: sunk.tolerance
    carries(head)
    text = [InText(own, 0.010, 2), InText(head, 0.010, 4), InText(sunk, 0.004, 3)]
    monkeypatch.setattr(callout, "sizes", lambda dd: text)
    part = xpert(head, sunk, deep)
    monkeypatch.setattr(td, "_dimxpert_part", lambda doc: part)
    td._dimxpert_set_tolerances(model(), {sunk.Name: {"plus": 0.07, "minus": 0.03}})
    rows = td._dimxpert_set_tolerances(model(), {deep.Name: {"plus": 0.5, "minus": 0}})["annotations"]
    assert [(r["plus"], r["minus"]) for r in rows] == [(0.127, -0.127), (0.07, -0.03), (0.5, 0)] and own.tolerance[1:] == pytest.approx((0.5, 0))
    text[0].kind = 4  # made symmetric: its lower limit is what was there before
    assert [(r["plus"], r["minus"]) for r in td._dimxpert_annotations(model(), part)][2] == (0.5, -0.5)
    deep.nominal = 0.0
    row = td._dimxpert_annotations(model(), part)[2]
    assert row["nominal"] is None and "plus" not in row and "not of one depth" in row["note"]
    assert pmi.characteristics([row], {}) == [[1, "CounterBore1", "Depth", None, None, None, None, "mm", None, None]]
    with pytest.raises(SwError, match="has no dimension in the model"):
        td._dimxpert_set_tolerances(model(), {deep.Name: {"plus": 0.5}})


def test_the_width_of_a_slot(xpert, monkeypatch):
    """15 x 25 in one text, the width first; as large as each other too. The text of a blind slot with round ends is only R: 'Bad variable type.'"""
    length, width = (Xpert(f"{kind}1@Slot1(25)", kind, 25.0, 0.127, -0.127, [shown(0.0, 0)]) for kind in ("Length", "Width"))
    width.GetDisplayEntity = lambda: carries(length)
    monkeypatch.setattr(callout, "sizes", lambda dd: [InText(length, 0.025, 8), InText(width, 0.025, 9)])
    part = xpert(length, width)
    monkeypatch.setattr(td, "_dimxpert_part", lambda doc: part)
    rows = td._dimxpert_set_tolerances(model(), {width.Name: {"plus": 0.1}})["annotations"]
    assert [r["plus"] for r in rows] == [0.127, 0.1]

    def fails(dd):
        raise pywintypes.com_error(-2147352568, "Bad variable type.", None, None)

    monkeypatch.setattr(callout, "sizes", fails)
    with pytest.raises(SwError, match=r"Width1@Slot1\(25\) has no dimension in the model"):
        td._dimxpert_set_tolerances(model(), {width.Name: {"plus": 0.1}})


@pytest.mark.parametrize("text, unit, listed", [("0.508", 1.0, 0.508), ("0.020", 25.4, 0.508), ("0,5", 1.0, 0.5), ("<MOD-DIAM>0.1", 1.0, 0.0)])
def test_the_profile_of_a_pocket(xpert, monkeypatch, text, unit, listed):
    """DimXpert has 0 for it, while its frame, which goes on the drawing, has 0.508."""
    frame = SimpleNamespace(GetType=lambda: 6, GetSpecificAnnotation=lambda: SimpleNamespace(GetFrameValues=lambda i: (text, "", "A", "B", "C")))
    pocket = SimpleNamespace(Name="Surface Profile1@Pocket1", Type=207, Tolerance=0.0, GetDisplayEntity=lambda: frame)
    xpert()
    monkeypatch.setattr(td.SW, "try_cast", lambda obj, iface: obj if iface in ("IAnnotation", "IDimXpertTolerance") else None)
    monkeypatch.setattr(td, "_length_unit", lambda doc: (unit, ""))
    assert td._dimxpert_annotations(model(), SimpleNamespace(GetAnnotations=lambda: [pocket]))[0]["tolerance"] == listed


@pytest.mark.parametrize("joined, lower", [(True, 0.08), (True, 0), (False, 0.08)])
def test_a_second_segment_that_dimxpert_does_not_know(xpert, monkeypatch, tmp_path, joined, lower):
    """It has a composite frame from outside as a position of 0.25 to A, B and C; the 0.08 to A in the segment joined to it, or 0 as at MMC, is in the frame alone. A frame of its own below is not that."""
    segments = ("0.25", "", "A", "B", "C<MOD-MMC>"), (str(lower), "", "A", "", "")
    gt = SimpleNamespace(GetFrameValues=lambda i: segments[i - 1], GetFrameSymbols3=lambda i: ("", "", "", "", "", "<MOD-MMC>" if i == 1 else ""), GetCompositeFrame2=lambda i: joined)
    row = SimpleNamespace(Name="Position1@Hole Pattern1", Type=201, Tolerance=0.25, ZoneType=1, Modifier=0, GetDisplayEntity=lambda: SimpleNamespace(GetType=lambda: 6, GetSpecificAnnotation=lambda: gt))
    xpert()
    monkeypatch.setattr(td.SW, "_C", SimpleNamespace(swGTol=6, swDimXpertMCM_MMC=2, swDimXpertMCM_LMC=1, swDimXpertPositionZoneType_CylindricalPosition=1, swDimXpertStraightnessZoneType_Cylindrical=1, swDimXpertOrientationZoneType_Cylindrical=1))
    monkeypatch.setattr(td.SW, "try_cast", lambda obj, iface: obj if iface in ("IAnnotation", "IDimXpertTolerance", "IDimXpertPositionTolerance") else None)
    monkeypatch.setattr(td, "_length_unit", lambda doc: (1.0, "mm"))
    listed = td._dimxpert_annotations(model(), part := SimpleNamespace(GetAnnotations=lambda: [row]))
    assert listed[0].get("lower") == (lower if joined else None)
    monkeypatch.setattr(pmi, "annotations", lambda doc: [])
    rows = pmi.write_list(SimpleNamespace(), part, listed, tmp_path / "c.csv", "")["rows"]
    assert [(r["type"], r["datum references"], r["upper"]) for r in rows] == [("Position Ø", "A | B | C(M)", 0.25), ("Position Ø, lower segment", "A", lower)][:1 + joined]


class XpertFrame:
    """A geometric tolerance of a DimXpert scheme with its frame. As in SolidWorks every look at the frame gives another object,
    and a segment is of no use once the object it came from is let go: seen to throw, and to give the value of another frame."""

    def __init__(self, name, tolerance, takes=True):
        self.Name, self.Type, self.xml, self.takes = name, 215, f"<PrimaryToleranceValue>{tolerance}</PrimaryToleranceValue>", takes

    Tolerance = property(lambda self: float(re.search(r">([^<]*)<", self.xml).group(1)))

    def GetDisplayEntity(self):
        return SimpleNamespace(GetType=lambda: 6, GetSpecificAnnotation=lambda: XpertGtol(self))


class XpertGtol:
    def __init__(self, of):
        self.of = of

    def GetFormat(self): return 2
    def ConvertFormat(self): return 1  # it is data already

    def GetFrame(self, i):
        owner, of = weakref.ref(self), self.of

        def held():
            if owner() is None:
                raise pywintypes.com_error(-2147417851, "The server threw an exception.", None, None)
            return True

        return SimpleNamespace(GetSymbolXml=lambda: held() and of.xml, SetSymbolXml=lambda xml: held() and of.takes and (setattr(of, "xml", xml) or True))


def test_several_geometric_tolerances_at_once(xpert, monkeypatch):
    """The frame of the first is still there when the last is changed, and all go back when one is refused."""
    flat, place, runout = XpertFrame("Flatness1@Plane1", 0.05), XpertFrame("Position1@Hole Pattern1", 0.5), XpertFrame("Runout1@Boss1", 0.1, takes=False)
    part = SimpleNamespace(GetAnnotations=lambda: (flat, place, runout))
    xpert()
    monkeypatch.setattr(td.SW._C, "GTOL_SW2022", 2, raising=False)
    monkeypatch.setattr(td.SW, "try_cast", lambda obj, iface: obj if iface in ("IAnnotation", "IDimXpertTolerance") else None)
    monkeypatch.setattr(td, "_length_unit", lambda doc: (1.0, "mm"))
    monkeypatch.setattr(td, "_dimxpert_part", lambda doc: part)
    doc = SimpleNamespace(ForceRebuild3=lambda top: True)
    out = td._dimxpert_set_tolerances(doc, {flat.Name: {"tolerance": 0.02}, place.Name: {"tolerance": 0.2}})
    assert out["changed"] == [flat.Name, place.Name] and [a["tolerance"] for a in out["annotations"]] == [0.02, 0.2, 0.1]
    with pytest.raises(SwError, match="rejected the tolerance on Runout1@Boss1"):
        td._dimxpert_set_tolerances(doc, {flat.Name: {"tolerance": 0.03}, place.Name: {"tolerance": 0.3}, runout.Name: {"tolerance": 0.3}})
    assert (flat.Tolerance, place.Tolerance) == (0.02, 0.2)


def test_what_could_not_be_put_back_is_named(xpert, monkeypatch):
    class Carried:
        """The tolerance of a model dimension that takes new limits the first `times` times only."""

        Type, limits = 2, (-0.0001, 0.0001)

        def __init__(self, times): self.times = times
        def GetMinValue(self): return self.limits[0]
        def GetMaxValue(self): return self.limits[1]

        def SetValues(self, low, high):
            self.times -= 1
            if self.times >= 0:
                self.limits = low, high
            return self.times >= 0

    a = Xpert("Diameter1@Boss1(30)", "Diameter", 30, 0.1, -0.1, [shown(0.03, 0)])
    b = Xpert("Diameter2@Boss1(20)", "Diameter", 20, 0.1, -0.1, [shown(0.02, 0)])
    a.dims[0].Tolerance, b.dims[0].Tolerance = Carried(1), Carried(0)
    part = xpert(a, b)
    monkeypatch.setattr(td, "_dimxpert_part", lambda doc: part)
    with pytest.raises(SwError, match=r"rejected the tolerance on Diameter2@Boss1\(20\)\. Diameter1@Boss1\(30\) could not be put back"):
        td._dimxpert_set_tolerances(SimpleNamespace(ForceRebuild3=lambda top: True), {a.Name: {"plus": 0.2}, b.Name: {"plus": 0.2}})


def test_a_scheme_is_deleted_only_for_one_that_can_be_made(monkeypatch):
    """A datum that is no plane or cylinder, or an option value that is refused, leaves the scheme as it was; when none comes
    out, the error says that the earlier one is gone."""
    scheme, stored = ["Flatness1"], []

    def face(plane=False, cylinder=False):
        surface = SimpleNamespace(IsPlane=lambda: plane, IsCylinder=lambda: cylinder)
        return SimpleNamespace(kind="face", obj=SimpleNamespace(GetSurface=lambda: surface), select=lambda doc, mark: None)

    refs = {"face@plane": face(plane=True), "face@bore": face(cylinder=True), "face@ball": face(), "edge@x": SimpleNamespace(kind="edge", obj=None)}
    part = SimpleNamespace(GetAnnotations=lambda: tuple(scheme), DeleteAllTolerances=scheme.clear, GetAutoDimSchemeOption=SimpleNamespace, AutoDimensionScheme=lambda opt: False)
    doc = SimpleNamespace(ClearSelection2=lambda all_: None)
    monkeypatch.setattr(td.SW, "active", lambda kind: doc)
    monkeypatch.setattr(td.SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(td.SW, "_C", SimpleNamespace(**{f"swDimXpertAutoDimScheme{k}": 1 for k in (
        "PartType_Prismatic", "ToleranceType_Geometric", "PatternType_Linear")}, swPartDimXpertGeometricPrimaryTolValue=1))
    monkeypatch.setattr(td.g, "resolve", lambda doc, name: refs[name])
    monkeypatch.setattr(td, "_dimxpert_part", lambda doc, create=True: part)
    monkeypatch.setattr(td, "_dimxpert_annotations", lambda doc, part: list(part.GetAnnotations()))

    @contextlib.contextmanager
    def options(doc, values):
        if values:
            raise SwError("did not take form")
        stored.append(values)
        yield

    monkeypatch.setattr(td, "_scheme_options", options)
    for datum in ("face@ball", "edge@x"):
        with pytest.raises(SwError, match=f"{datum} is not a planar or cylindrical face"):
            td.dimxpert(datums=["face@plane", "face@bore", datum])
    with pytest.raises(SwError, match="did not take form"):
        td.dimxpert(datums=["face@plane"], values={"form": 0.03})
    assert scheme == ["Flatness1"] and not stored
    with pytest.raises(SwError, match="The scheme the part had before is gone"):
        td.dimxpert(datums=["face@plane"])
    with pytest.raises(SwError, match="no annotations") as e:  # now there was none
        td.dimxpert(datums=["face@plane"])
    assert "before" not in str(e.value)


class Frame:
    """A feature control frame with its annotation; `lost` are the parts it does not take, without a word from SolidWorks."""

    def __init__(self, lost=(), bent=False):
        self.lost, self.style, self.values, self.has, self.deleted = lost, 2 if bent else 1, {}, {}, False
        if "SetAllOver" not in lost:
            self.SetAllOver = lambda on: self.put("all_over", on)

    def put(self, name, value):
        if name not in self.lost:
            self.has[name] = value
        return name not in self.lost

    def GetAnnotation(self): return self
    def GetLeaderStyle(self): return self.style
    def GetLeaderPerpendicular(self): return False
    def GetSmartArrowHeadStyle(self): return True
    def SetLeader3(self, style, *_): self.style = style if "leader" not in self.lost else self.style
    def SetFrameSymbols2(self, *_): return None

    def SetFrameValues2(self, segment, *texts):
        self.values[segment] = texts
        return True

    def SetPTZHeight2(self, frame, tol, shown, height): return self.put("zone", height)
    def GetPTZHeight2(self, frame, tol): return True, "zone" in self.has, self.has.get("zone", "")
    def SetAllAroundThisSide(self, on): self.put("all_around", on)
    def GetAllAroundThisSide(self): return self.has.get("all_around", False)
    def GetAllOver(self): return self.has.get("all_over", False)
    def SetBetweenTwoPoints(self, on, *ends): self.put("between", ends)
    def GetBetweenTwoPoints(self): return "between" in self.has
    def GetBetweenTwoPointsText(self, i): return self.has["between"][i]
    def SetCompositeFrame(self, on): self.put("composite", on)
    def GetCompositeFrame(self): return self.has.get("composite", False)
    def CanConvertFormat(self): return bool(self.values) and "data" not in self.lost  # an empty frame cannot become data
    def GetTextFormat(self, i): return SimpleNamespace(TypeFaceName="Arial")


@pytest.fixture
def new_frame(monkeypatch):
    """new_frame(frame, **arguments): add_geometric_tolerance on a mm part where SolidWorks makes this frame."""
    made = []
    doc = SimpleNamespace(ClearSelection2=lambda all_: None, InsertGtol=lambda: made[-1])
    monkeypatch.setattr(td.SW, "_C", SimpleNamespace(swBENT=2, swLS_SMART=0))
    monkeypatch.setattr(td.SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(td, "_annotated_doc", lambda: doc)
    monkeypatch.setattr(td, "_length_unit", lambda doc: (1.0, "mm"))
    monkeypatch.setattr(td, "_place", lambda *a: None)
    monkeypatch.setattr(td, "_delete", lambda doc, frame: setattr(frame, "deleted", True))
    monkeypatch.setattr(td.g, "resolve", lambda doc, face: SimpleNamespace(kind="face", obj=None, select=lambda doc, append: None))
    monkeypatch.setattr(td.g, "placement", lambda doc, comp: None)

    def add(frame, characteristic, tolerance=0.2, **more):
        made.append(frame)
        return td.add_geometric_tolerance("face:1", characteristic, tolerance, **more)

    return add


@pytest.mark.parametrize("characteristic, more, says", [
    *((c, {}, "measured from a datum") for c in ("angularity", "perpendicularity", "parallelism", "concentricity", "symmetry", "circular_runout", "total_runout")),
    *((c, {"diameter_zone": True}, "diameter_zone does not go with") for c in ("flatness", "circularity", "cylindricity", "profile_line", "profile_surface")),
    *((c, {"diameter_zone": True, "datums": ["A"]}, "diameter_zone does not go with") for c in ("symmetry", "circular_runout", "total_runout")),
    *((c, {"material_condition": "mmc"}, "material_condition does not go with") for c in ("circularity", "cylindricity", "profile_line", "profile_surface")),
    *((c, {"material_condition": "lmc", "datums": ["A"]}, "material_condition does not go with") for c in ("circular_runout", "total_runout")),
    ("profile_surface", {"composite": {"tolerance": 0.1, "material_condition": "mmc"}}, "material_condition does not go with"),
    ("flatness", {"projected_zone": 12}, "projected_zone does not go with flatness; it is for angularity, perpendicularity, parallelism, position"),
    *(("position", {"projected_zone": v}, "above 0") for v in (0, -1, math.nan, math.inf)), *(("flatness", {"tolerance": v}, "above 0") for v in (math.nan, math.inf)),
    ("profile_surface", {"unequal": math.nan}, "between 0 and the tolerance")])
def test_frames_that_no_standard_has(new_frame, characteristic, more, says):
    frame = Frame()
    with pytest.raises(SwError, match=says):
        new_frame(frame, characteristic, **more)
    assert not frame.values


@pytest.mark.parametrize("characteristic, more, text", [
    ("position", {}, "|position|0.2|"), ("profile_surface", {}, "|profile_surface|0.2|"), ("flatness", {"material_condition": "mmc"}, "|flatness|0.2(M)|"),
    ("straightness", {"diameter_zone": True, "material_condition": "mmc"}, "|straightness|Ø0.2(M)|"),
    ("concentricity", {"diameter_zone": True, "material_condition": "mmc", "datums": ["A"]}, "|concentricity|Ø0.2(M)|A"), ("symmetry", {"material_condition": "lmc", "datums": ["A"]}, "|symmetry|0.2(L)|A"),
    ("perpendicularity", {"diameter_zone": True, "projected_zone": 12, "datums": ["A"]}, "|perpendicularity|Ø0.2|A")])
def test_frames_that_a_standard_has(new_frame, characteristic, more, text):
    assert new_frame(Frame(), characteristic, **more)["feature_control_frame"] == text


COVERS = [({"applies_to": "all_around"}, "all_around", "all around"), ({"applies_to": "all_over"}, "all_over", "all over"), ({"between": ["x", "y"]}, "between", "between X and Y")]


@pytest.mark.parametrize("more, part, text", COVERS)
def test_what_a_frame_covers_is_read_back(new_frame, more, part, text):
    """The leader is bent, as only that shows the circle; and a frame that does not take what it is to cover does not stay."""
    frame = Frame()
    out = new_frame(frame, "profile_surface", **more)
    assert frame.has[part] == (("X", "Y") if part == "between" else True) and out.get("applies_to", out.get("between")) in (part, ["X", "Y"])
    assert frame.style == (1 if part == "between" else 2) and not frame.deleted
    for lost in (part, "leader")[:1 if part == "between" else 2]:
        frame = Frame(lost=[lost])
        with pytest.raises(SwError, match=f"did not take '{text}' into the frame"):
            new_frame(frame, "profile_surface", **more)
        assert frame.deleted


def test_parts_a_frame_does_not_take(new_frame):
    for lost, more, says in (("zone", {"projected_zone": 12}, "did not take the projected zone of 12 mm"), ("composite", {"composite": {"tolerance": 0.1}}, "did not join the two segments")):
        with pytest.raises(SwError, match=says):
            new_frame(frame := Frame(lost=[lost]), "position", **more)
        assert frame.deleted
    with pytest.raises(SwError, match="needs SOLIDWORKS 2026 SP2"):
        new_frame(frame := Frame(lost=["SetAllOver"]), "profile_surface", applies_to="all_over")
    assert frame.deleted


def test_becoming_data_does_not_cost_the_frame_what_it_covers(new_frame, monkeypatch):
    """The unequal zone is written into the frame as data; what that takes out of the frame is set again."""
    frame = Frame()
    monkeypatch.setattr(td, "_set_unequal", lambda gt, text: gt.has.clear() or float(text))
    out = new_frame(frame, "profile_surface", unequal=0.1, applies_to="all_around")
    assert out["unequal_mm"] == 0.1 and "note" not in out and frame.has == {"all_around": True} and frame.values[1][0] == "0.2"


def test_an_unequal_zone_is_text_where_the_frame_cannot_become_data(new_frame):
    frame = Frame(lost=["data"])
    out = new_frame(frame, "profile_surface", unequal=0.1)
    assert "as text in the frame" in out["note"] and "unequal_mm" not in out
    assert frame.values[1][0] == '0.2 <FONT name="Segoe UI Symbol">Ⓤ<FONT name="Arial"> 0.1'


@pytest.mark.parametrize("kind", ["part", "drawing"])
def test_a_change_of_unit_tells_of_the_frames(monkeypatch, kind):
    """The numbers in a frame are text and do not follow; only a change of the unit says so, not one of the decimals."""
    prefs = {"swUnitSystem": 5, "swUnitsLinear": 0, "swUnitsLinearDecimalPlaces": 2, "swDetailingDimensionStandard": 1}
    names = [*prefs, *tools_doc.UNIT_SYSTEMS.values(), *tools_doc.STANDARDS.values()]
    C = SimpleNamespace(**{n: n for n in names}, swGTol=6, swDatumTag=1, swDatumTargetSym=2, swSFSymbol=3, swWeldSymbol=4, swDisplayDimension=5)

    def put(which, option, value):
        prefs[which] = value
        if which == "swUnitSystem":
            prefs["swUnitsLinear"] = value  # each system has its own length

    marks = [SimpleNamespace(GetType=lambda t=t: t, GetName=lambda: "DetailItem1") for t in (6, 1, 6)]
    ext = SimpleNamespace(GetUserPreferenceInteger=lambda which, option: prefs[which], SetUserPreferenceInteger=put, GetAnnotations=lambda: marks)
    doc = SimpleNamespace(Extension=ext, GetViews=lambda: [[SimpleNamespace(GetAnnotations=lambda: None), SimpleNamespace(GetAnnotations=lambda: marks)]],
                          GetType=lambda: {"part": 1, "drawing": 3}[kind], FirstFeature=lambda: None)
    monkeypatch.setattr(td.SW, "_C", C)
    monkeypatch.setattr(td.SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(td.SW, "active", lambda *a: doc)
    monkeypatch.setattr(td.SW, "drawing", lambda d: d)
    for module in (pmi, tools_doc):
        monkeypatch.setattr(module, "doc_kind", lambda d: kind)
    monkeypatch.setattr(tools_weldment, "_bead_folders", lambda d: [])
    assert "warning" not in tools_doc.document_settings(decimals=3)
    assert "The numbers of the 2 feature control frames here did not change" in tools_doc.document_settings(units="ips")["warning"]
    assert "warning" not in tools_doc.document_settings(units="ips")  # inches already
    marks.clear()
    assert "warning" not in tools_doc.document_settings(units="mmgs")
