"""Assemblies, inspection and tolerance stacks: what can be checked without SolidWorks, with small fakes for its objects."""

from __future__ import annotations

import contextlib
import math
import re
from pathlib import Path
from types import SimpleNamespace

import guard
import pytest

from solidworks_mcp import geometry as g
from solidworks_mcp import registry, relink, shapes
from solidworks_mcp import tools_assembly as ta
from solidworks_mcp import tools_features as tf
from solidworks_mcp import tools_inspect as ti
from solidworks_mcp.com import SW, SolidWorks
from solidworks_mcp.config import Settings
from solidworks_mcp.errors import SwError
from solidworks_mcp.tools_guide import GUIDES

N = "normal"

# the constants the code under test reads, with their values in swconst.tlb
CONSTANTS = {
    "swDimensionParamTypeDoubleLinear": 0, "swDimensionParamTypeDoubleAngular": 1, "swThisConfiguration": 1, "swAllConfiguration": 2,
    "swSpecifyConfiguration": 3, "swSetValue_InThisConfiguration": 1, "swSetValue_InAllConfigurations": 2,
    "swSetValue_InSpecificConfigurations": 3, "swSuppressFeature": 0, "swUnSuppressFeature": 1, "swUnSuppressDependent": 2,
    "swComponentSuppressed": 0, "swComponentLightweight": 1, "swComponentFullyResolved": 2, "swComponentFullyLightweight": 4,
    "swTolNONE": 0, "swTolBASIC": 1, "swTolBILAT": 2, "swTolSYMMETRIC": 4, "swTolMIN": 5, "swTolMAX": 6, "swTolFIT": 7, "swTolFITWITHTOL": 8,
    "swTolFITTOLONLY": 9, "swTolBLOCK": 10, "swTolGeneral": 11, "swDelete_Absorbed": 1, "swUnderConstrained": 2, "swFullyConstrained": 3,
    "swOverConstrained": 4, "swNoSolution": 5, "swInvalidSolution": 6,
    "swMateCOINCIDENT": 0, "swMateCONCENTRIC": 1, "swMatePERPENDICULAR": 2, "swMatePARALLEL": 3, "swMateTANGENT": 4, "swMateDISTANCE": 5,
    "swMateANGLE": 6, "swMateSYMMETRIC": 8, "swMateCAMFOLLOWER": 9, "swMateGEAR": 10, "swMateWIDTH": 11, "swMateRACKPINION": 13, "swMateLOCK": 16,
    "swMateSCREW": 17, "swMateLINEARCOUPLER": 18, "swMateUNIVERSALJOINT": 19, "swMateSLOT": 21, "swMateHINGE": 22, "swMateAlignALIGNED": 0, "swMateAlignANTI_ALIGNED": 1,
    "swComponentRigidSolving": 0, "swComponentFlexibleSolving": 1, "swRefPlaneReferenceConstraint_Distance": 8,
    "swSelEDGES": 1, "swSelFACES": 2, "swSelVERTICES": 3, "swSelDATUMPLANES": 4, "swSelDATUMAXES": 5, "swSelDATUMPOINTS": 6, "swSelCOMPONENTS": 20,
    "swSelSKETCHSEGS": 10, "swSelSKETCHPOINTS": 11, "swSelEXTSKETCHSEGS": 24, "swSelEXTSKETCHPOINTS": 25,
    "swMateAlignCLOSEST": 2, "swHingeMateEntityType_Concentric": 0, "swHingeMateEntityType_Coincident": 1, "swDistancePerRevolution": 1, "swRevolutionsPerUnitLength": 0, "swMateWidth_Centered": 0,
    "swSlotMateConstraintOption_Free": 0, "swSlotMateConstraintOption_Centered": 1, "swSlotMateConstraintOption_Distance": 2, "swSlotMateConstraintOption_Percent": 3,
    "swFmAEMRotationalMotor": 78, "swFmAEMLinearMotor": 77, "swMotionStudyTypePhysicalSimulation": 2,
    "swMassPropertyMomentAboutCenterOfMass": 0, "swUsePositiveInertiaTensorNotation": 770, "swDetailingNoOptionSpecified": 0,
}


@pytest.fixture
def sw(monkeypatch):
    """SW without SolidWorks: fakes are passed through as they are. Set `doc` on it to make a fake document active."""
    monkeypatch.setattr(SW, "_C", SimpleNamespace(**CONSTANTS))
    monkeypatch.setattr(SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(SW, "try_cast", lambda obj, iface: obj)
    monkeypatch.setattr(SW, "rebuild", lambda doc: doc.rebuilt.append(1) or True)
    monkeypatch.setattr(ti, "_name_array", list)
    monkeypatch.setattr(ta, "_dispatch_array", list)
    monkeypatch.setattr(ti, "_dispatch_array", list)

    def use(doc):
        monkeypatch.setattr(SW, "active", lambda kind=None: doc)
        return doc

    return use


class Feature:
    """A feature of the tree: a chain of siblings, sub-features, an error and suppression per configuration."""

    def __init__(self, name, type="Extrusion", error=0, warning=False, subs=(), children=()):
        self.Name, self.type, self.error, self.warning, self.subs, self.children = name, type, error, warning, list(subs), list(children)
        self.suppressed, self.next = False, None
        for a, b in zip(self.subs, self.subs[1:]):
            a.next = b

    def GetTypeName2(self): return self.type
    def GetErrorCode2(self): return (self.error, self.warning)
    def GetFirstSubFeature(self): return self.subs[0] if self.subs else None
    def GetNextSubFeature(self): return self.next
    def GetNextFeature(self): return self.next
    def IsSuppressed(self): return self.suppressed
    def GetChildren(self): return self.children
    def IsSuppressed2(self, option, names): return (self.suppressed,)

    def SetSuppression2(self, action, option, names):
        self.suppressed = action == 0
        if action in (0, 2):  # suppressing takes the dependents along, and so does swUnSuppressDependent
            for c in self.children:
                c.suppressed = self.suppressed
        return True


class Doc:
    """A document made of features, dimensions and components."""

    def __init__(self, kind, features=(), dims=None, comps=(), configs=("Default",)):
        self.kind, self.features, self.dims, self.comps, self.configs = kind, list(features), dims or {}, list(comps), list(configs)
        self.rebuilt: list[int] = []
        self.exploded = False
        for a, b in zip(self.features, self.features[1:]):
            a.next = b
        self.SketchManager = SimpleNamespace(ActiveSketch=None)
        self.ConfigurationManager = SimpleNamespace(ActiveConfiguration=SimpleNamespace(Name=self.configs[0]))

    def GetType(self): return {"part": 1, "assembly": 2, "drawing": 3}[self.kind]
    def GetTitle(self): return "Fake"
    def FirstFeature(self): return self.features[0] if self.features else None
    def FeatureByName(self, name): return next((f for f in self.features if f.Name == name), None)
    def GetComponents(self, top): return self.comps
    def Parameter(self, name): return self.dims.get(name)
    def GetConfigurationNames(self): return self.configs
    def ClearSelection2(self, all): pass
    def IsExploded(self): return self.exploded


# ------------------------------------------------------------------------------------------------ tolerance stacks


def test_worst_case_of_a_formula_is_its_real_extreme():
    # both are even about the mid-limits, so every linear sensitivity is zero although the result moves
    r = shapes.formula_stack("hypot(dx, dy)", {"dx": (0, 0.1, 0.1, N), "dy": (0, 0.1, 0.1, N)}, samples=2000)
    assert r["worst_case"] == pytest.approx((0, 0.1 * math.sqrt(2))) and r["worst_case_linear"] == pytest.approx((0, 0)) and r["nonlinear"]
    # the maximum lies inside the tolerance (at 0 deg), on none of its limits
    r = shapes.formula_stack("L * cos(radians(t))", {"L": (100, 0, 0, N), "t": (0.7, 2, 2, N)}, samples=2000)
    assert r["worst_case"] == pytest.approx((100 * math.cos(math.radians(2.7)), 100), abs=1e-9)
    # several rises and falls within the band
    r = shapes.formula_stack("sin(10 * a) * b", {"a": (0, 1, 1, N), "b": (1, 0.1, 0.1, N)}, samples=2000)
    assert r["worst_case"] == pytest.approx((-1.1, 1.1), abs=1e-9)
    # more contributors than corners can be listed for
    many = {f"x{i}": (10, 0.1, 0.2, N) for i in range(15)}
    assert shapes.formula_stack("+".join(many), many, samples=1000)["worst_case"] == pytest.approx((150 - 3, 150 + 1.5))


def test_formula_without_a_value_is_explained():
    with pytest.raises(SwError, match=r"a = 1.01"):  # fine at nominal, outside its domain at the upper limit
        shapes.formula_stack("acos(a)", {"a": (1, 0.01, 0.02, N)}, samples=1000)
    with pytest.raises(SwError, match="root of a negative number at .*c = -0.0001"):
        shapes.formula_stack("c ** 0.5", {"c": (0.01, 0.0101, 0.0101, N)}, samples=1000)
    with pytest.raises(SwError, match="at nominal"):
        shapes.formula_stack("1 / a", {"a": (0, 0.1, 0.1, N)}, samples=1000)
    with pytest.raises(SwError, match="at nominal"):  # not worked out digit by digit
        shapes.formula_stack("9 ** 9 ** 9", {"a": (0, 0.1, 0.1, N)}, samples=1000)
    with pytest.raises(SwError, match="sin is a function"):
        shapes.formula("sin", ["a"])
    with pytest.raises(SwError, match="not valid"):
        shapes.formula("sin(a, a)", ["a"])({"a": 1.0})
    # exactly on the edge of the domain there is a value on one side only
    assert shapes.formula_stack("sqrt(a)", {"a": (0, 0, 0, N)}, samples=1000)["worst_case"] == (0, 0)


def test_stack_that_meets_its_limits_exactly_is_ok():
    chain = [{"nominal": 10.3, "plus": 0.1, "minus": 0.1}, {"nominal": 10, "plus": 0.1, "minus": 0.1, "direction": -1}]
    r = ti.tolerance_stack(contributors=chain, requirement={"min": 0.1, "max": 0.5})
    assert r["worst_case"] == [0.1, 0.5] and r["worst_case_ok"] is True
    chain[0]["nominal"] = 10.2
    r = ti.tolerance_stack(contributors=chain, requirement={"min": 0})
    assert r["worst_case_ok"] is True and math.copysign(1, r["worst_case"][0]) == 1  # 0.0, not -0.0
    assert ti.tolerance_stack(contributors=chain, requirement={"min": 0.001})["worst_case_ok"] is False


def test_stack_refuses_keys_it_would_not_read():
    c = [{"nominal": 10.2, "plus": 0.3}]
    with pytest.raises(SwError, match="requirement has no minimum"):
        ti.tolerance_stack(contributors=c, requirement={"minimum": 10})
    with pytest.raises(SwError, match="is above max"):
        ti.tolerance_stack(contributors=c, requirement={"min": 2, "max": 1})
    with pytest.raises(SwError, match="nominal contributor has no tol;"):
        ti.tolerance_stack(contributors=[{"nominal": 10, "tol": 0.1}])
    with pytest.raises(SwError, match="gdt contributor has no plus"):
        ti.tolerance_stack(contributors=[{"gdt": "position", "tolerance": 0.1, "plus": 0.1}])
    with pytest.raises(SwError, match="needs dimension, nominal or gdt"):
        ti.tolerance_stack(contributors=[{"nominel": 10}])
    with pytest.raises(SwError, match="below the lower"):
        ti.tolerance_stack(contributors=[{"nominal": 10, "plus": -0.2, "minus": 0.1}])
    r = ti.tolerance_stack(contributors=c)
    assert ti.tolerance_stack(contributors=r["contributors"])["worst_case"] == r["worst_case"]  # its own rows are accepted


def test_limits_on_one_side_of_nominal(sw):
    sw(Doc("part", dims={"F7": dimension(0.02, tol=7, limits=(2.0e-5, 4.1e-5), fit="F7"), "g6": dimension(0.01, tol=7, limits=(-1.4e-5, -5e-6), fit="g6")}))

    def worst(**limits): return ti.tolerance_stack(contributors=[{"nominal": 20, **limits}])["worst_case"]

    for name, band, signed in (("F7", [20.02, 20.041], (0.02, 0.041)), ("g6", [9.986, 9.995], (-0.014, -0.005))):
        r = ti.tolerance_stack(contributors=[{"dimension": name}])
        assert r["worst_case"] == band and (r["contributors"][0]["lower"], r["contributors"][0]["upper"]) == signed
        assert ti.tolerance_stack(contributors=r["contributors"])["worst_case"] == band  # its own rows are accepted
    assert worst(lower=0.02, upper=0.041) == [20.02, 20.041] and worst(lower=-0.1, upper=0.1) == [19.9, 20.1]
    assert worst(plus=0.1, minus=-0.1) == [19.9, 20.1] and worst(plus=0, minus=-0.2) == [19.8, 20]  # a lower deviation with its sign: nothing else it can be
    assert worst(plus=-0.005, minus=-0.014) == worst(plus=-0.005, minus=0.014) == [19.986, 19.995]
    assert ti.tolerance_stack(contributors=[{"dimension": "F7", "lower": 0, "upper": 0.02}])["worst_case"] == [20, 20.02]
    for given, why in ((dict(plus=0.041, minus=-0.02), "minus -0.02 is not clear.*lower 0.02 and upper 0.041"), (dict(plus=-0.2), "does not say where the lower one is"),
                       (dict(upper=0.1), "go together"), (dict(lower=0.02, upper=0.041, plus=0.05), "something else"), (dict(lower=0.2, upper=0.1), "below the lower")):
        with pytest.raises(SwError, match=why):
            worst(**given)
    assert "No tolerance on #1" in ti.tolerance_stack(contributors=[{"nominal": 20, "lower": 0.1, "upper": 0.1}])["warning"]


def test_expression_verdicts_follow_the_real_range():
    c = [{"name": "dx", "nominal": 0, "plus": 0.1}, {"name": "dy", "nominal": 0, "plus": 0.1}, {"name": "k", "nominal": 1}]
    r = ti.tolerance_stack(contributors=c, expression="k * hypot(dx, dy)", requirement={"max": 0.05}, samples=2000)
    assert r["worst_case"] == [0, 0.1414] and r["worst_case_ok"] is False and r["rss_ok"] is False
    assert "not linear" in r["warning"] and "No tolerance on k" in r["warning"] and r["worst_case_linear"] == [0, 0]
    r = ti.tolerance_stack(contributors=c, expression="dx - dy + k", requirement={"min": 0.8, "max": 1.2}, samples=2000)
    assert r["worst_case"] == [0.8, 1.2] and r["worst_case_ok"] is True and "worst_case_linear" not in r


def dimension(value, kind=0, tol=0, limits=(0.0, 0.0), valid=(0.0, 0.0), fit=""):
    t = SimpleNamespace(Type=tol, GetMaxValue=lambda: limits[1], GetMinValue=lambda: limits[0], GetMaxValue2=lambda: (0, valid[1]),
                        GetMinValue2=lambda: (0, valid[0]), GetHoleFitValue=lambda: fit, GetShaftFitValue=lambda: "")
    return SimpleNamespace(GetType=lambda: kind, SystemValue=value, Tolerance=t)


def test_stack_reads_model_dimensions_in_their_unit(sw):
    sw(Doc("part", dims={
        "L": dimension(0.1, tol=2, limits=(-0.0002, 0.0002)), "A": dimension(math.radians(30), kind=1, tol=4, limits=(0.0, math.radians(0.5))),
        "N": dimension(6, kind=2), "H7": dimension(0.01, tol=7, limits=(0.0, 1.5e-5), fit="H7"), "sym": dimension(0.02, tol=4, limits=(0.0, 0.0001)),
        "max": dimension(0.02, tol=6, limits=(-0.0001, 0.0001)), "general": dimension(0.02, tol=11, limits=(-0.0001, 0.0001)),
        "bad fit": dimension(0.02, tol=7, fit="ZZ9")}))
    r = ti.tolerance_stack(expression="L * cos(radians(theta)) * n", samples=2000, contributors=[
        {"name": "L", "dimension": "L"}, {"name": "theta", "dimension": "A"}, {"name": "n", "dimension": "N"}])
    assert r["nominal"] == pytest.approx(600 * math.cos(math.radians(30)), abs=1e-3)
    theta, n = r["contributors"][1:]
    assert (theta["nominal"], theta["plus"], theta["minus"], theta["unit"]) == (30, 0.5, 0.5, "deg") and (n["nominal"], n["unit"]) == (6, "count")
    with pytest.raises(SwError, match="an angle, not a length"):
        ti.tolerance_stack(contributors=[{"dimension": "A"}])
    assert ti.tolerance_stack(contributors=[{"dimension": "A", "sensitivity": 0.1}])["worst_case"] == [2.95, 3.05]
    assert ti.tolerance_stack(contributors=[{"dimension": "H7"}])["worst_case"] == [10, 10.015]
    assert ti.tolerance_stack(contributors=[{"dimension": "sym"}])["worst_case"] == [19.9, 20.1]  # SolidWorks keeps only the plus side
    for name, why in (("max", "one side only"), ("general", "general tolerance"), ("bad fit", "no limits for the fit ZZ9")):
        with pytest.raises(SwError, match=why):
            ti.tolerance_stack(contributors=[{"dimension": name}])
        assert ti.tolerance_stack(contributors=[{"dimension": name, "plus": 0.2, "minus": 0.1}])["worst_case"] == [19.9, 20.2]


# ------------------------------------------------------------------------------------------------ inspection


def test_weld_beads_are_listed_in_place_of_their_folder(sw):
    """SolidWorks keeps them two levels below a folder, sorted by size; a feature list that shows the folder says nothing of a bead that is suppressed."""
    beads = [Feature("Weld Bead1", "CosmeticWeldBead"), Feature("Weld Bead2", "CosmeticWeldBead"), Feature("Weld Bead3", "CosmeticWeldBead", 1)]
    beads[1].suppressed = True
    sizes = [Feature("5mm Weld", "CosmeticWeldSubFolder", subs=beads[:2]), Feature("8mm Weld", "CosmeticWeldSubFolder", subs=beads[2:])]
    doc = sw(Doc("part", [Feature("Boss", "Boss"), Feature("Weld Folder", "CosmeticWeldCutList", subs=sizes), Feature("Cut", "Cut")]))
    assert [f.Name for f in g.tree_features(doc)] == ["Boss", "Weld Bead1", "Weld Bead2", "Weld Bead3", "Cut"]
    listed = {r["name"]: r for r in ti.list_features()["features"]}
    assert list(listed) == ["Boss", "Weld Bead1", "Weld Bead2", "Weld Bead3", "Cut"] and listed["Weld Bead2"]["suppressed"] and "suppressed" not in listed["Weld Bead1"]
    assert [e["feature"] for e in ti.rebuild_errors(doc)] == ["Weld Bead3"]
    # their folder stands before the feature whose change broke one of them
    assert list(tf._errors_after(doc, "Cut")) == list(relink._wrong(doc)) == ["Weld Bead3"]


def test_mate_errors_are_reported(sw):
    mates = [Feature("Coincident1", "MateCoincident"), Feature("Concentric1", "MateConcentric", 46, True), Feature("Concentric2", "MateConcentric", 47)]
    doc = sw(Doc("assembly", [Feature("Front", "RefPlane"), Feature("Mates", "MateGroup", 1, True, subs=mates)]))
    assert [e["feature"] for e in ti.rebuild_errors(doc)] == ["Concentric1", "Concentric2"]
    tree = ti.list_features()
    assert tree["rebuild_errors"] == 2 and [r["name"] for r in tree["features"]] == ["Front", "Concentric1", "Concentric2"]
    assert tree["features"][1]["rebuild"].startswith("warning") and tree["features"][2]["rebuild"].startswith("error")
    assert ti.rebuild()["ok"] is False
    for m in mates:
        m.error = 0
    doc.features[1].error = 0
    assert ti.list_features()["rebuild_errors"] == 0 and len(ti.list_features()["features"]) == 1


class Dim:
    """A driving dimension with a value per configuration."""

    def __init__(self, configs, value, refuses=()):
        self.values, self.refuses, self.own = dict.fromkeys(configs, value), refuses, set()

    def GetType(self): return 0
    def GetValue3(self, option, names): return tuple(self.values[n] / 0.0254 for n in (names or list(self.values)[:1]))  # a document in inches

    def GetSystemValue3(self, option, names):  # 0 for a configuration that is not active and has no value of its own
        active = next(iter(self.values))
        return tuple(self.values[n] if n == active or n in self.own else 0.0 for n in (names or [active]))

    def SetSystemValue3(self, value, where, names):
        if value in self.refuses:
            return 2
        self.values.update(dict.fromkeys(names or self.values, value))
        self.own.update(names or [])
        return 0


def test_set_dimensions_changes_all_or_nothing(sw):
    configs = ["Default", "Long"]
    a, b = Dim(configs, 0.010), Dim(configs, 0.005, refuses=(0.1,))
    a.SetSystemValue3(0.030, 3, ["Long"])  # restored per configuration, not from the active one
    assert [ti._value_in(b, n) for n in (None, *configs)] == pytest.approx([0.005] * 3)
    doc = sw(Doc("part", dims={"D1@A": a, "D1@B": b, "D1@C": Dim(configs, 0.001, refuses=(0.1,))}, configs=configs))
    with pytest.raises(SwError, match="No dimension named 'D9@A'.*Nothing was changed"):
        ti.set_dimensions(values={"D1@A": 12, "D9@A": 5})
    assert a.values == {"Default": 0.010, "Long": 0.030}
    with pytest.raises(SwError, match="outside a limit mate's range. Nothing was changed"):
        ti.set_dimensions(values={"D1@A": 12, "D1@B": 100})
    assert a.values == {"Default": 0.010, "Long": 0.030} and doc.rebuilt
    with pytest.raises(SwError, match="Nothing was changed"):
        ti.set_dimensions(values={"D1@B": 6, "D1@A": 12, "D1@C": 100})
    assert b.values == pytest.approx({"Default": 0.005, "Long": 0.005})  # and not 0 in the other configuration
    assert ti.set_dimensions(values={"D1@A": 12, "D1@B": 6})["changed"] == {"D1@A": 12, "D1@B": 6}
    assert set(a.values.values()) == {0.012}


def test_set_dimensions_does_not_take_a_limit_angle_below_zero(sw):
    """SolidWorks answers that it did, and leaves the part on the side of the positive value."""
    class Angle(Dim):
        def GetType(self): return CONSTANTS["swDimensionParamTypeDoubleAngular"]

    turn, slide = Angle(["Default"], 0.2), Dim(["Default"], 0.01)
    sw(Doc("assembly", [Feature("LimitAngle1", "MateLimitAngleDim"), Feature("LimitDistance1", "MateLimitDistanceDim")], dims={"D1@LimitAngle1": turn, "D1@LimitDistance1": slide}))
    with pytest.raises(SwError, match="D1@LimitAngle1 = -5 would put the parts where 5 puts them. Nothing was changed"):
        ti.set_dimensions(values={"D1@LimitDistance1": 12, "D1@LimitAngle1": -5})
    assert turn.values == {"Default": 0.2} and slide.values == {"Default": 0.01}
    assert ti.set_dimensions(values={"D1@LimitAngle1": 5})["changed"] == {"D1@LimitAngle1": 5}


def test_unsuppress_leaves_dependents_and_names_them(sw):
    fillet = Feature("Fillet3")
    boss = Feature("Boss2", children=[fillet])
    sw(Doc("part", [boss, fillet]))
    assert ti.feature_action(features=["Boss2"], action="suppress") == {"suppress": ["Boss2"]} and fillet.suppressed
    out = ti.feature_action(features=["Boss2"], action="unsuppress")
    assert not boss.suppressed and fillet.suppressed and out["still_suppressed"] == ["Fillet3"]
    assert "still_suppressed" not in ti.feature_action(features=["Boss2", "Fillet3"], action="unsuppress") and not fillet.suppressed
    with pytest.raises(SwError, match="No feature named 'Boss9'.*Nothing was changed"):
        ti.feature_action(features=["Boss2", "Boss9"], action="suppress")
    assert not boss.suppressed


def test_configuration_table_checks_everything_first(sw):
    doc = sw(Doc("part", [Feature("Cut1")], dims={"D1@A": Dim(["Default"], 0.010), "D2@A": Dim(["Default"], 0.004)}))
    rows = [{"config": "Default", "dimensions": {"D2@A": 4}}]
    out = ti.configuration_table(rows=rows, columns=["D1@A"])  # a column list that leaves out a dimension of the rows
    assert out["configurations"] == [{"config": "Default", "D1@A": 10, "D2@A": 4}] and out["active"] == "Default"
    with pytest.raises(SwError, match="No dimension named 'D3@A'"):
        ti.configuration_table(rows=[*rows, {"config": "-001", "dimensions": {"D3@A": 4}}])
    with pytest.raises(SwError, match=r"rows\[1\]: no feature named 'Cut9'"):
        ti.configuration_table(rows=[*rows, {"config": "-001", "suppress": ["Cut9"]}])
    with pytest.raises(SwError, match="must be a number"):
        ti.configuration_table(rows=[{"config": "Default", "dimensions": {"D2@A": "wide"}}])
    assert doc.configs == ["Default"] and doc.dims["D2@A"].values == {"Default": 0.004}


def test_face_reference_takes_the_component():
    assert ti._face_of_component("face:3", "Bracket-1") == ("face:Bracket-1/3", "Bracket-1")
    assert ti._face_of_component("face@1,2,3", "Sub-1/Bolt-2") == ("face@Sub-1/Bolt-2/1,2,3", "Sub-1/Bolt-2")
    assert ti._face_of_component("face:Bolt-2/3", None) == ("face:Bolt-2/3", "Bolt-2")
    assert ti._face_of_component("face:Bolt-2/3", "Bolt-2") == ("face:Bolt-2/3", "Bolt-2")
    assert ti._face_of_component("face:3", None) == ("face:3", None)


class Placed:
    """A component's transform: a quarter turn about z and a shift, as SolidWorks stores it (rows are the turned axes)."""

    def __init__(self, shown=(0.1, 0, 0), assembled=(0.01, 0, 0)):
        turn = [0, 1, 0, -1, 0, 0, 0, 0, 1]
        self.Transform2 = SimpleNamespace(ArrayData=[*turn, *shown, 1, 0, 0, 0])
        self.home = SimpleNamespace(ArrayData=[*turn, *assembled, 1, 0, 0, 0])

    def GetSpecificTransform(self, ignore_explode): return self.home if ignore_explode else self.Transform2


class Block:
    """A box-shaped body from the origin to (x, y, z)."""

    def __init__(self, *size): self.size = size
    def GetExtremePoint(self, *d): return (True, *(s if v > 0 else 0.0 for v, s in zip(d, self.size)))


def test_extent_is_exact_and_as_assembled(sw):
    assert ti._extent([(Block(1, 2, 3), None)]) == ([0, 0, 0], [1, 2, 3])
    lo, hi = ti._extent([(Block(0.04, 0.02, 0.01), g.Placement(Placed(), assembled=True)), (Block(0.001, 0.001, 0.001), None)])
    assert lo == pytest.approx([-0.01, 0, 0]) and hi == pytest.approx([0.01, 0.04, 0.01])  # turned, at its assembled place
    assert ti._extent([]) is None


def test_near_measures_to_the_entity_itself(sw):
    plate = SimpleNamespace(GetClosestPointOn=lambda x, y, z: (min(max(x, 0.0), 0.2), min(max(y, 0.0), 0.1), 0.0))
    assert ti._distance_from([95, 5, 0], None)(plate) == 0  # its centre is 95 mm away
    assert ti._distance_from([210, 5, 0], None)(plate) == 10
    with pytest.raises(SwError, match="near must be"):
        ti._distance_from([1, 2], None)


def test_inertia_about_a_point_and_in_a_frame():
    # a 2 kg box of 0.3 x 0.2 x 0.1 m about its centre, seen from its corner: 1/3 m (b^2 + c^2), and products -m/4 a b
    m, (a, b, c) = 2.0, (0.3, 0.2, 0.1)
    at_com = [[m / 12 * (b * b + c * c), 0, 0], [0, m / 12 * (a * a + c * c), 0], [0, 0, m / 12 * (a * a + b * b)]]
    model = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
    corner = ti.inertia_in(at_com, m, [a / 2, b / 2, c / 2], model)
    assert [corner[i][i] for i in range(3)] == pytest.approx([m / 3 * (b * b + c * c), m / 3 * (a * a + c * c), m / 3 * (a * a + b * b)])
    assert (corner[0][1], corner[0][2], corner[1][2]) == pytest.approx((-m / 4 * a * b, -m / 4 * a * c, -m / 4 * b * c))
    turned = ti.inertia_in(at_com, m, [a / 2, b / 2, c / 2], [[0, 1, 0], [-1, 0, 0], [0, 0, 1]])  # x along the model's y
    assert (turned[0][0], turned[1][1], turned[0][1]) == pytest.approx((corner[1][1], corner[0][0], -corner[0][1]))
    assert list(ti._inertia_row(corner)) == ["Ixx", "Ixy", "Ixz", "Iyy", "Iyz", "Izz"] and ti._inertia_row(corner)["Ixy"] == pytest.approx(-m / 4 * a * b * 1e6)


def test_mass_properties_checks_what_it_is_asked_for(sw):
    doc = sw(Doc("assembly", comps=[Component("a-1"), Component("off-1", state=0)]))
    for args, why in ((dict(bodies=["Body1"]), "bodies needs a part"), (dict(components=[]), "at least one"), (dict(components=["b-1"]), "No component named"), (dict(about=[1, 2]), "about must be"),
                      (dict(components=["off-1"]), "has no mass here"), (dict(about=[0, 0, 0], coordinate_system="CS"), "not both")):
        with pytest.raises(SwError, match=why):
            ti.mass_properties(**args)
    doc.kind = "part"
    for args, why in ((dict(components=["a-1"]), "needs an assembly"), (dict(by_component=True), "needs an assembly")):
        with pytest.raises(SwError, match=why):
            ti.mass_properties(**args)


def weighed(sw, comps, exploded=False, **args):
    """mass_properties of an assembly that SolidWorks weighs as 0.1 kg at x = 120 mm, whatever is in it."""
    unit = [1e-5, 0, 0, 0, 1e-5, 0, 0, 0, 1e-5]
    mass = SimpleNamespace(IncludeHiddenBodiesOrComponents=True, Recalculate=lambda: True, Mass=0.1, CenterOfMass=(0.12, 0, 0), GetMomentOfInertia=lambda about: unit, Volume=1e-4,
                           PrincipalMomentsOfInertia=(1e-5,) * 3, PrincipalAxesOfInertia=lambda i: [float(i == j) for j in range(3)], SurfaceArea=1e-3, Density=1000)
    doc = sw(Doc("assembly", comps=comps))
    doc.exploded = exploded
    doc.Extension = SimpleNamespace(CreateMassProperty2=lambda: mass, GetUserPreferenceToggle=lambda *a: False)
    return ti.mass_properties(**args)


def test_masses_in_a_component_frame_are_as_assembled(sw):
    frame = Feature("CS1", "CoordSys")
    frame.GetDefinition = lambda: SimpleNamespace(Transform=SimpleNamespace(ArrayData=[1, 0, 0, 0, 1, 0, 0, 0, 1, 0.01, 0, 0, 1, 0, 0, 0]))
    flap = Located("flap-1", at=(100, 0, 0), features=[frame], material="Steel")
    home = flap.Transform2
    flap.GetSpecificTransform = lambda ignore_explode: home if ignore_explode else flap.Transform2
    flat = weighed(sw, [flap], coordinate_system="flap-1/CS1")
    # 0.1 kg at x = 120 mm, 10 mm from the origin of the frame: Iyy = 10 + 0.1 * 10^2 kg mm2
    assert flat["in_coordinate_system"]["center_of_mass_mm"] == [10, 0, 0] and flat["in_coordinate_system"]["inertia_kg_mm2"]["Iyy"] == pytest.approx(20) and "warning" not in flat
    flap.Transform2 = Located("x", at=(100, 200, 0)).Transform2
    assert weighed(sw, [flap], exploded=True, coordinate_system="flap-1/CS1") == flat
    assert "about is a point of the assembled state" in weighed(sw, [flap], exploded=True, about=[0, 0, 0])["warning"]


def test_masses_say_what_makes_them_doubtful(sw, tmp_path):
    comps = [Located("Kit-1", "C:\\w\\kit.SLDASM"), Located("Kit-1/bolt-1"), Located("Kit-1/gone-1", str(tmp_path / "gone.SLDPRT"), state=0), Located("rib-1", "C:\\w\\rib.SLDPRT", material="Steel"),
             Located("rib-2", "C:\\w\\rib.SLDPRT", config="-002"), Located("room-1", "C:\\w\\room.SLDPRT", envelope=True), Located("off-1", __file__, state=0), Located("pin-1", "C:\\w\\pin.SLDPRT", state=1),
             Located("Kit-1/bolt-2", state=1)]
    comps[7].model = comps[8].model = None  # what the lightweight bolt does not tell, the other one does
    out = weighed(sw, comps)
    assert out["file_missing"] == ["Kit-1/gone-1"] and "Kit-1/gone-1 is missing" in out["warning"] and "off-1" not in out["warning"]
    assert "No material on bolt.SLDPRT, rib.SLDPRT:" in out["warning"] and "whether they have a material: pin-1." in out["warning"]  # rib in its other configuration
    out = weighed(sw, comps, components=["rib-1"])
    assert "warning" not in out and "file_missing" not in out
    assert "room.SLDPRT" in weighed(sw, comps, components=["room-1"])["warning"] and weighed(sw, comps, components=["Kit-1"])["file_missing"] == ["Kit-1/gone-1"]


def test_box_leaves_out_envelopes_and_names_missing_files(sw, tmp_path):
    comps = [Located("a-1"), Located("room-1", "C:\\w\\room.SLDASM", envelope=True), Located("room-1/wall-1"), Located("hall-1", envelope=True), Located("gone-1", str(tmp_path / "gone.SLDPRT"), state=0)]
    sizes = {"a-1": 0.01, "room-1/wall-1": 2.0, "hall-1": 3.0}
    for c in comps:
        body = Block(*[sizes.get(c.Name2, 0)] * 3)
        body.Visible = True
        c.GetBodies2 = lambda kind, c=c, body=body: [body] if kind == 0 and c.Name2 in sizes else None
    sw(Doc("assembly", comps=comps))
    out = ti.bounding_box()
    assert out["size"] == [10, 10, 10] and out["envelopes_left_out"] == ["room-1", "hall-1"] and out["file_missing"] == ["gone-1"] and "not in this box" in out["warning"]
    sw(Doc("assembly", comps=comps[1:4]))
    with pytest.raises(SwError, match="no visible bodies to measure besides its envelopes .room-1, hall-1"):
        ti.bounding_box()


def test_picture_keeps_all_of_a_dark_model():
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (400, 400))
    draw = ImageDraw.Draw(im)
    for y in range(400):  # the usual background, near black at the bottom
        draw.line([(0, y), (400, y)], fill=(60 - y // 8, 69 - y // 7, 83 - y // 6))
    draw.rectangle((150, 40, 250, 380), fill=(22, 22, 22))
    out = ti.fit_crop(im, 300, 300, margin=0)
    assert [out.getpixel((150, y)) for y in (3, 296)] == [(22, 22, 22)] * 2


def test_screenshot_does_not_write_in_read_only_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, read_only=True, audit_enabled=False)))
    tool = next(t for t, _ in registry.TOOLS if t.__name__ == "screenshot")
    with pytest.raises(SwError, match="read-only mode"):
        tool(save_as="shot.png")
    with pytest.raises(guard.Refused, match="tried to connect"):  # without a file it goes on to SolidWorks
        tool()


# ------------------------------------------------------------------------------------------------ assemblies


def test_limit_mate_starts_inside_its_limits():
    assert ta._start_value(None, 5, 20, "distance") == 5 and ta._start_value(None, -20, -5, "angle") == -5 and ta._start_value(None, -20, 20, "angle") == 0
    assert ta._start_value(12, 5, 20, "distance") == 12
    with pytest.raises(SwError, match="distance 0 is outside the limits 5 to 20"):
        ta._start_value(0, 5, 20, "distance")


def mated(sw, monkeypatch, adds=lambda: None, comps=(), **args):
    """add_mate on stand-ins: the result, and what SolidWorks was given (the mate data, or the arguments of AddMate5). `adds`
    does to the assembly what the new mate would."""
    class Data:
        def SetEntitiesToMate(self, kind, entities): pass

    given = []
    made = Feature("New1", "Mate")
    made.Select2 = lambda *a: True
    group = Feature("Mates", "MateGroup")
    doc = sw(Doc("assembly", [group], comps=comps))

    def add(data):
        given.append(data)
        group.subs.append(made)
        made.error = adds() or 0
        return object()

    doc.CreateMateData = lambda kind: Data()
    doc.CreateMate = add
    doc.AddMate5 = lambda *a: (add(a), 1)
    doc.Extension = SimpleNamespace(DeleteSelection2=lambda option: group.subs.remove(made))
    doc.FeatureByName = lambda name: next((f for f in group.subs if f.Name == name), None)
    monkeypatch.setattr(SW, "assembly", lambda d: d)
    monkeypatch.setattr(g, "resolve", lambda d, ref: SimpleNamespace(obj=ref))
    monkeypatch.setattr(g, "select", lambda *a, **k: None)
    monkeypatch.setattr(ta, "_transform", lambda values: SimpleNamespace(ArrayData=list(values)))
    try:
        return ta.add_mate(refs=["face:a-1/0", "face:b-1/0"], **args), given[0]
    finally:
        assert (made in group.subs) is bool(given and not made.error)


def test_mates_take_their_options_or_say_so(sw, monkeypatch):
    make = lambda **args: mated(sw, monkeypatch, **args)
    for args in (dict(type="hinge", faces=["a", "b"]), dict(type="slot"), dict(type="screw", distance=2), dict(type="symmetric", plane="p")):
        out, data = make(alignment="anti_aligned", **args)
        assert data.MateAlignment == 1 and "warning" not in out
        if args["type"] != "symmetric":
            assert not hasattr(make(**args)[1], "MateAlignment")  # closest: left to SolidWorks
    out, data = make(type="slot", slot_position="distance", distance=5, flip=True)
    assert (data.Constraint, data.Distance, data.FlipDirection) == (2, 0.005, True) and "warning" not in out
    data = make(type="slot", slot_position="percent")[1]
    assert data.Percent == 50 and not hasattr(data, "FlipDirection") and make(type="slot", slot_position="percent", percent=25)[1].Percent == 25  # of 100
    out, data = make(type="slot", distance=5)
    assert data.Constraint == 0 and "distance had no effect: slot_position='free' does not take it" in out["warning"]
    assert "alignment, minimum had no effect" in make(type="gear", ratio=[1, 2], alignment="aligned", minimum=0.5, distance=0)[0]["warning"]
    assert "limit_angle mate besides the hinge" in make(type="hinge", faces=["a", "b"], minimum=-20, maximum=20)[0]["warning"]
    for given, instead in ((dict(minimum=-40, maximum=-10), "flip=true, angle=10, minimum=10, maximum=40"), (dict(angle=-5, minimum=-10, maximum=40, flip=True), "flip=false, angle=5, minimum=-40, maximum=10")):
        with pytest.raises(SwError, match=f"starts below 0 deg.*{instead}"):
            make(type="limit_angle", **given)
    assert make(type="limit_angle", minimum=-10, maximum=40)[1].Angle == 0
    assert make(type="angle", angle=30)[1][8] == pytest.approx(math.radians(30)) and make(type="distance", distance=0)[1][3] == 0
    for args, why in ((dict(type="angle", distance=30), "type='angle' needs angle= .degrees"), (dict(type="distance"), "type='distance' needs distance= .mm.*also when it is 0"),
                      (dict(type="slot", slot_position="distance"), "slot_position='distance' needs distance="), (dict(type="slot", slot_position="percent", percent=150), "from 0 to 100")):
        with pytest.raises(SwError, match=why):
            make(**args)


class Component:
    def __init__(self, name, path="C:\\w\\bolt.SLDPRT", config="Default", state=2, mass=0.1, material="", excluded=False, envelope=False, props=None):
        self.Name2, self.path, self.ReferencedConfiguration, self.state, self.mass = name, path, config, state, mass
        self.ExcludeFromBOM, self.envelope = excluded, envelope
        props = props or {}
        manager = lambda cfg: SimpleNamespace(Get6=lambda field, cached: (0, "", props.get((cfg, field), ""), True, False))
        self.model = SimpleNamespace(GetMaterialPropertyName2=lambda cfg: (material, "db"), ConfigurationManager=SimpleNamespace(ActiveConfiguration=SimpleNamespace(Name="Default")), Extension=SimpleNamespace(CustomPropertyManager=manager))

    IsVirtual, Solving = False, 0

    def GetPathName(self): return self.path
    def GetSuppression2(self): return self.state
    def IsSuppressed(self): return self.state in (0, 1, 4)  # as SolidWorks answers: also for lightweight ones
    def IsEnvelope(self): return self.envelope
    def GetModelDoc2(self): return self.model


class Mass:
    """Mass of the selected components, or of the whole assembly (its top level)."""

    def __init__(self, comps): self.comps = self.SelectedItems = [c for c in comps if "/" not in c.Name2 and c.state != 0]
    def Recalculate(self): return True
    @property
    def Mass(self): return sum(c.mass for c in self.SelectedItems)


def bill(sw, comps, **args):
    doc = sw(Doc("assembly", comps=comps))
    doc.GetLightWeightComponentCount = lambda: 0
    doc.Extension = SimpleNamespace(CreateMassProperty2=lambda: Mass(comps))
    return ta.bom(**args)


def test_bom_counts_each_part_once_and_each_configuration_apart(sw):
    kit = "C:\\w\\kit.SLDASM"
    comps = [Component("Kit-1/bolt-1", material="Steel"), Component("Kit-1/bolt-2", material="Steel"), Component("Kit-1", kit, mass=0.2),
             Component("spacer-1", "C:\\w\\spacer.SLDPRT", "-001", mass=0.01, material="Steel", props={("-001", "PartNo"): "SP-001", ("", "Description"): "Spacer"}),
             Component("spacer-2", "C:\\w\\spacer.SLDPRT", "-002", mass=0.05, material="Steel", props={("-002", "PartNo"): "SP-002", ("", "PartNo"): "SP"}),
             Component("bolt-9", __file__, state=0)]
    top = bill(sw, comps)
    assert [(r["file"], r["qty"], r["total_mass_g"]) for r in top["lines"]] == [("kit.SLDASM", 1, 200), ("spacer.SLDPRT", 1, 50), ("spacer.SLDPRT", 1, 10)]
    assert [(r["configuration"], r["part_no"], r["description"]) for r in top["lines"][1:]] == [("-002", "SP-002", None), ("-001", "SP-001", "Spacer")]
    assert top["total_mass_g"] == 260 and "warning" not in top  # the sub-assembly itself has no material, and needs none
    parts = bill(sw, comps, top_level_only=False)
    assert [(r["file"], r["qty"]) for r in parts["lines"]] == [("bolt.SLDPRT", 2), ("spacer.SLDPRT", 1), ("spacer.SLDPRT", 1)]
    assert parts["parts"] == 4 and parts["total_mass_g"] == 260 and "warning" not in parts


def test_bom_names_what_it_leaves_out_or_guesses(sw):
    comps = [Component("Kit-1", "C:\\w\\kit.SLDASM", mass=0.1), Component("Kit-1/bolt-1"), Component("jig-1", "C:\\w\\jig.SLDPRT", excluded=True, material="Steel"),
             Component("room-1", "C:\\w\\room.SLDASM", envelope=True), Component("room-1/wall-1", "C:\\w\\wall.SLDPRT"), Component("pin-1", "C:\\w\\pin.SLDPRT", state=1, material="Steel")]
    out = bill(sw, comps)
    assert out["excluded"] == ["jig-1", "room-1"] and [r["file"] for r in out["lines"]] == ["kit.SLDASM", "pin.SLDPRT"]  # a lightweight one counts
    assert "No material on ['bolt.SLDPRT']" in out["warning"]  # inside the sub-assembly
    comps[5].model = None
    out = bill(sw, comps)
    assert out["not_loaded"] == ["pin-1"] and "pin-1" in out["warning"]
    heavy = [Component("Kit-1", "C:\\w\\kit.SLDASM", mass=0.3), Component("Kit-1/bolt-1", material="Steel")]
    assert "itself weighs 300.00 g" in bill(sw, heavy, top_level_only=False)["warning"]


def test_missing_file_is_not_a_suppressed_component(sw, tmp_path):
    there = tmp_path / "there.SLDPRT"
    there.write_bytes(b"")
    comps = [Component("bolt-1", str(there), material="Steel"), Component("off-1", str(there), state=0), Component("gone-1", str(tmp_path / "gone.SLDPRT"), state=0),
             Component("inner^Kit-1", str(tmp_path / "temporary.SLDPRT"), state=0)]
    comps[3].IsVirtual = True
    assert [c.Name2 for c in comps if g.is_missing(c)] == ["gone-1"]
    out = bill(sw, comps)
    assert out["file_missing"] == ["gone-1"] and "gone-1 is missing" in out["warning"] and out["parts"] == 1


class Located(Component):
    """A component with a place, features of its own and a box around it."""

    def __init__(self, name, path="C:\\w\\bolt.SLDPRT", at=(0, 0, 0), turn=(0, 0, 0), features=(), box=(0, 0, 0, 10, 10, 10), root=False, **more):
        super().__init__(name, path, **more)
        self.features, self.box, self.root, self.fixed, self.asked = list(features), box, root, False, []
        for a, b in zip(self.features, self.features[1:]):
            a.next = b
        self.Transform2 = SimpleNamespace(ArrayData=[v for row in g.rotation(list(turn)) for v in row] + [v / 1000 for v in at] + [1, 0, 0, 0])

    def GetSpecificTransform(self, ignore_explode): return self.Transform2
    def FirstFeature(self): return self.features[0] if self.features else None
    def FeatureByName(self, name): return next((f for f in self.features if f.Name == name), None)
    def IsRoot(self): return self.root
    def IsFixed(self): return self.fixed
    def IsHidden(self, consider): return False
    def GetConstrainedStatus(self): return 2
    def GetBox(self, planes, sketches): return tuple(v / 1000 for v in self.box)


@pytest.mark.parametrize("exploded", [False, True])
def test_refused_mate_puts_components_back_where_they_were_assembled(sw, monkeypatch, exploded):
    view = SimpleNamespace(on=False)

    class Cover(Located):
        """Shown 50 mm further up while the assembly is exploded; what is set is the place where it is shown."""

        def GetSpecificTransform(self, ignore_explode): return SimpleNamespace(ArrayData=self.home)
        @property
        def Transform2(self): return SimpleNamespace(ArrayData=[v + (0.05 if i == 11 and view.on else 0) for i, v in enumerate(self.home)])
        @Transform2.setter
        def Transform2(self, t): self.home = [v - (0.05 if i == 11 and view.on else 0) for i, v in enumerate(t.ArrayData)]

    cover = Cover("cover-1", at=(3, 4, 30))
    view.on = exploded
    monkeypatch.setattr(Doc, "IsExploded", lambda d: view.on)
    monkeypatch.setattr(Doc, "GetExplodedViewNames", lambda d: ["Exploded View1"], raising=False)
    monkeypatch.setattr(Doc, "ShowExploded2", lambda d, show, name: setattr(view, "on", show), raising=False)

    def pulled():  # the mate pulls the cover to the base, and then contradicts another one
        cover.home = [*cover.home[:9], 0, 0, 0.010, 1, 0, 0, 0]
        return 47

    with pytest.raises(SwError, match="was taken out again"):
        mated(sw, monkeypatch, pulled, [cover], type="concentric")
    assert cover.home[9:12] == pytest.approx([0.003, 0.004, 0.030]) and view.on is exploded


def test_the_exploded_view_that_was_shown_comes_back(sw):
    shown = []
    asm = SimpleNamespace(IsExploded=lambda: True, GetExplodedViewNames=lambda: ("Exploded View1", "Service"), ShowExploded2=lambda show, name: shown.append((show, name)),
                          rebuilt=[], Extension=SimpleNamespace(IsExploded=lambda: (True, "Service")))
    with ta._collapsed(asm):
        assert shown == [(False, "Service")]
    assert shown[1:] == [(True, "Service")]


def tree():
    return [Feature("Vorne", "RefPlane"), Feature("Oben", "RefPlane"), Feature("Rechts", "RefPlane"), Feature("Plane1", "RefPlane"),
            Feature("Axis1", "RefAxis"), Feature("1/4-20 Tapped Hole1", "HoleWzd")]


def test_references_into_components(sw):
    kit = "C:\\w\\kit.SLDASM"
    comps = [Located("Kit-1", kit, features=tree()[:3]), Located("Kit-1/pin-2", features=tree()), Located("pin-1", features=tree()), Located("off-1", state=0),
             Located("Kit-1/nut-1", features=tree())]
    top = Feature("Top/bottom", "RefPlane")
    doc = Doc("assembly", [Feature("Front Plane", "RefPlane"), Feature("Top Plane", "RefPlane"), Feature("Right Plane", "RefPlane"), top], comps=comps)

    def found(ref):
        r = g.resolve(doc, ref)
        return r.component, r.obj.Name

    assert found("plane:Top") == (None, "Top Plane") and found("plane:pin-1/Top") == ("pin-1", "Oben")  # whatever the template calls it
    assert found("plane:Kit-1/right") == ("Kit-1", "Rechts") and found("axis:Kit-1/pin-2/Axis1") == ("Kit-1/pin-2", "Axis1")
    assert found("axis: pin-2/Axis1") == ("Kit-1/pin-2", "Axis1")  # one name in the whole assembly needs no path
    assert found("pin-1/Plane1") == ("pin-1", "Plane1") and found("pin-1/Front Plane") == ("pin-1", "Vorne")
    assert found("feature:pin-1/1/4-20 Tapped Hole1") == ("pin-1", "1/4-20 Tapped Hole1") and found("Top/bottom") == (None, "Top/bottom")
    for ref, why in (("plane:pin-1/Plane7", "nothing named 'Plane7' in pin-1. It has Vorne, Oben, Rechts, Plane1"), ("coord:pin-1/CS1", "has no coordinate system"),
                     ("plane:pin-9/Top", "begins with no component"), ("plane:off-1/Top", "off-1 is suppressed"), ("Plane7", "Nothing named 'Plane7'")):
        with pytest.raises(SwError, match=why):
            g.resolve(doc, ref)


def test_turns_about_the_assembly_axes():
    # about X, then Y, then Z, the axes standing still; the rows are where the component's own axes point
    assert g.rotation([0, 0, 90])[0] == pytest.approx([0, 1, 0]) and g.rotation([90, 0, 90])[2] == pytest.approx([1, 0, 0])
    assert [list(map(round, r)) for r in g.rotation([90, 90, 0])] == [[0, 0, -1], [1, 0, 0], [0, -1, 0]]
    for turn in ([0, 0, 0], [30, 40, 50], [-170, -80, 175], [0, 90, 20], [0, -90, -35], [180, 0, 0], [0, 0, 180], [45, 0, 0]):
        assert g.angles(g.rotation(turn)) == pytest.approx(turn, abs=1e-4)
    for a, b in zip(g.rotation(g.angles(g.rotation([25, 90, 60]))), g.rotation([25, 90, 60])):  # the same orientation, told as [0, 90, 35]
        assert a == pytest.approx(b)
    assert g.angles(g.rotation([25, 90, 60])) == pytest.approx([0, 90, 35])


def mate(name, kind, type, *ends, value=None, limits=(0, 0), angle=False, alignment=2, flipped=False, error=0, suppressed=False):
    f = Feature(name, kind, error=error)
    d = SimpleNamespace(GetType=lambda: int(angle), SystemValue=value, FullName=f"D1@{name}@Kit.Assembly")
    shown = SimpleNamespace(GetDimension2=lambda i: d) if value is not None else None
    entities = [SimpleNamespace(ReferenceComponent=c, ReferenceType2=t) for c, t in ends]
    f.GetSpecificFeature2 = lambda: SimpleNamespace(Type=type, GetMateEntityCount=lambda: len(ends), MateEntity=lambda i: entities[i], DisplayDimension2=lambda i: shown,
                                                    MinimumVariation=limits[0], MaximumVariation=limits[1], Alignment=alignment, Flipped=flipped)
    f.suppressed = suppressed
    return f


def test_mates_are_listed_with_what_they_tie(sw):
    root, lid, pin, base = Located("Kit", root=True), Located("lid-1"), Located("Sub-1/pin-1"), Located("base-1")
    base.fixed = True
    gears = mate("GearMate1", "MateGearDim", 10, (lid, 2), (pin, 2), value=20.0)
    gears.GetDefinition = lambda: SimpleNamespace(GearRatioNumerator=20.0, GearRatioDenominator=40.0, Reverse=False)
    folder = [Feature("Folder1", "FtrFolder"), Feature("Folder1___EndTag___", "FtrFolder")]
    sw(Doc("assembly", [Feature("Mates", "MateGroup", subs=[
        mate("Coincident1", "MateCoincident", 0, (lid, 4), (root, 4), alignment=1), folder[0], gears, folder[1],
        mate("LimitDistance1", "MateLimitDistanceDim", 5, (lid, 2), (base, 2), value=0.003, limits=(-0.002, 0.017), alignment=0, flipped=True),
        mate("Angle1", "MatePlanarAngleDim", 6, (pin, 5), (base, 2), value=math.radians(30), angle=True, suppressed=True),
        mate("Lock1", "MateLock", 16, (lid, 0), (base, 0), error=47)])], comps=[lid, pin, base, Located("Sub-1", "C:\\w\\sub.SLDASM")]))
    out = ta.list_mates()
    assert out["count"] == 5 and out["in_error"] == 1 and out["can_move"] == ["Sub-1", "lid-1"]
    rows = {r["name"]: r for r in out["mates"]}
    assert rows["Coincident1"] == {"name": "Coincident1", "type": "coincident", "components": ["lid-1", "assembly"], "entities": ["plane", "plane"], "alignment": "anti_aligned"}
    assert rows["LimitDistance1"] == {"name": "LimitDistance1", "type": "limit_distance", "components": ["lid-1", "base-1"], "entities": ["face", "face"], "value": 3, "unit": "mm",
                                      "dimension": "D1@LimitDistance1", "minimum": 1, "maximum": 20, "alignment": "aligned", "flipped": True}
    assert (rows["Angle1"]["value"], rows["Angle1"]["unit"], rows["Angle1"]["suppressed"]) == (30, "deg", True)
    assert rows["GearMate1"]["ratio"] == [40, 20] and rows["Lock1"]["entities"] == ["component"] * 2 and rows["Lock1"]["error"].startswith("error")
    assert [r["name"] for r in ta.list_mates(component="Sub-1")["mates"]] == ["GearMate1", "Angle1"]  # held by a part inside it
    assert [r["name"] for r in ta.list_mates(component="comp:pin-1")["mates"]] == ["GearMate1", "Angle1"]


def test_components_within_limits_are_told_from_held_ones(sw):
    """SolidWorks calls a slide between two stops fully constrained, and what is bolted to it as well."""
    slide, lid, base = Located("slide-1"), Located("lid-1"), Located("base-1")
    base.fixed, slide.GetConstrainedStatus, lid.GetConstrainedStatus = True, lambda: 3, lambda: 3
    stop = mate("LimitDistance1", "MateLimitDistanceDim", 5, (slide, 2), (base, 2), value=0.003, limits=(-0.002, 0.017))
    sw(Doc("assembly", [Feature("Mates", "MateGroup", subs=[stop, mate("Coincident1", "MateCoincident", 0, (lid, 2), (slide, 2))])], comps=[slide, lid, base]))
    out = ta.list_mates()
    assert out["can_move"] == [] and out["within_limits"] == {"slide-1": ["LimitDistance1"]} and "with what is fastened to them, unless another mate holds them too" in out["note"]
    assert "within_limits" not in ta.list_mates(component="lid-1") and "within_limits" in ta.list_mates(component="slide-1")
    out = ta.list_components()
    assert [(r.get("constrained"), r.get("limit_mates")) for r in out["components"]] == [("fully", ["LimitDistance1"]), ("fully", None), (None, None)] and out["note"].startswith("limit_mates: ")
    slide.GetConstrainedStatus = lambda: 2
    assert "within_limits" not in ta.list_mates() and "note" not in ta.list_components()
    slide.GetConstrainedStatus, stop.suppressed = lambda: 3, True
    assert "within_limits" not in ta.list_mates()


def test_edit_component_refuses_before_it_changes(sw, monkeypatch, tmp_path):
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, audit_enabled=False)))
    comps = [Located("a-1", at=(1, 2, 3)), Located("b-1"), Located("Sub-1/c-1"), Located("off-1", str(tmp_path / "gone.SLDPRT"), state=0)]
    for c in comps:
        c.GetID = lambda c=c: c.Name2
        c.GetConfigurationNames = lambda: ("Default", "-001")
    sw(Doc("assembly", comps=comps))
    for args, why in ((dict(components=["a-1"], action="move"), "needs position, offset or rotation"), (dict(components=["a-1", "b-1"], action="move", position=[0, 0, 0]), "one component"),
                      (dict(components=["a-1"], action="move", offset=[1, 2]), "needs three numbers"), (dict(components=["c-1"], action="fix"), "Sub-1/c-1 belongs to a sub-assembly"),
                      (dict(components=["off-1"], action="hide"), "its file is missing"), (dict(components=["a-1"], action="configuration"), "Give the name"),
                      (dict(components=["a-1"], action="configuration", configuration="-002"), "no configuration '-002'.*'-001'"), (dict(components=["x-1"], action="hide"), "No component named"),
                      (dict(components=["a-1"], action="replace"), "replace needs path")):
        with pytest.raises(SwError, match=why):
            ta.edit_component(**args)
    assert comps[0].ReferencedConfiguration == "Default"


@pytest.mark.parametrize("copy", [True, False])
def test_missing_file_gives_way_to_another_one(sw, monkeypatch, tmp_path, copy):
    """SolidWorks loads a file in the place of a missing one when it is that file under another name. For any other it asks for the right one
    in a dialog, unless the file is open: then the component stays suppressed, and is inserted anew where it stood."""
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, audit_enabled=False)))
    new = tmp_path / "new.SLDPRT"
    new.touch()
    opened, picked = [], []

    class Slot(Located):
        def GetID(self): return self.number
        def GetModelDoc2(self): return None
        def Select4(self, append, data, inside): return picked.append(self) or True

        def SetSuppression2(self, state):
            assert opened, "SolidWorks asks for the file in a dialog"
            self.state = state if copy else self.state
            return 2  # it says that either way

    base, gone = Slot("base-1", at=(0, 0, 0)), Slot("gone-1", str(tmp_path / "gone.SLDPRT"), at=(80, 5, 0), turn=(0, 0, 30), state=0)
    base.number, gone.number = 1, 2
    gone.fixed, place = True, gone.Transform2.ArrayData
    group = Feature("Mates", "MateGroup", subs=[mate("Concentric1", "MateConcentric", 1, (gone, 2), (base, 2)), mate("Lock1", "MateLock", 16, (base, 0), (base, 0))])
    doc = sw(Doc("assembly", [group], comps=[base, gone]))
    doc.FeatureByName = lambda name: next((f for f in group.subs if f.Name == name), None)

    def replace(file, configuration, everywhere, choice, reattach):
        gone.path, gone.Name2 = file, "new-1"
        return True

    def insert(path, configuration):
        doc.comps.append(Slot("new-2", path, config=configuration))
        doc.comps[-1].number = 3
        return {"component": "new-2"}

    def delete(how):
        doc.comps.remove(picked[-1])
        group.subs = [f for f in group.subs if f.Name != "Concentric1"]

    @contextlib.contextmanager
    def loaded(doc, path):
        opened.append(path)
        yield SimpleNamespace(GetConfigurationNames=lambda: ("Default", "-002"))
        opened.clear()

    doc.ReplaceComponents2, doc.Extension = replace, SimpleNamespace(DeleteSelection2=delete)
    doc.FixComponent = lambda: setattr(picked[-1], "fixed", True)
    for where, name, stand in ((SW, "assembly", lambda d: d), (ta, "known_as", lambda path: path), (ta, "_loaded", loaded), (ta, "_keeping_configuration", lambda model: contextlib.nullcontext()), (ta, "insert_component", insert),
                               (ta, "_transform", lambda values: SimpleNamespace(ArrayData=list(values)))):
        monkeypatch.setattr(where, name, stand)
    monkeypatch.setattr(SW, "_C", SimpleNamespace(**CONSTANTS, swReplaceComponentsConfiguration_MatchName=0))
    out = ta.edit_component(components=["gone-1"], action="replace", path="new.SLDPRT")
    row, = out["components"]
    assert row["name"] == ("new-1" if copy else "new-2") and row["origin_mm"] == [80, 5, 0] and row["rotation_deg"] == [0, 0, 30] and row["fixed"] and "suppressed" not in row
    assert [c.Name2 for c in doc.comps] == ["base-1", row["name"]] and doc.comps[-1].Transform2.ArrayData[:12] == pytest.approx(place[:12])
    if copy:
        assert "warning" not in out
    else:
        assert "new-2 was inserted anew where gone-1 stood" in out["warning"] and "went with it (Concentric1): add them again" in out["warning"]


def test_suppressed_component_is_loaded_while_its_file_is_exchanged(sw, monkeypatch, tmp_path):
    """One that sleeps through it keeps the number of the old file, and SolidWorks asks for that in a dialog once it is brought back."""
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, audit_enabled=False)))
    for name in ("old.SLDPRT", "new.SLDPRT"):
        (tmp_path / name).touch()
    seen, loads = [], [True]

    class Slot(Located):
        def GetID(self): return int(self.Name2[-1])
        def GetModelDoc2(self): return None
        def Select4(self, append, data, inside): return True

        def SetSuppression2(self, state):
            if state == 0 or loads[0]:
                self.state = state
            return 2

    comps = [Slot("old-1", str(tmp_path / "old.SLDPRT"), state=0), Slot("old-2", str(tmp_path / "old.SLDPRT")), Slot("old-3", str(tmp_path / "old.SLDPRT"), state=0)]
    doc = sw(Doc("assembly", comps=comps))

    def replace(file, configuration, everywhere, choice, reattach):
        seen.append([c.state for c in comps])
        for c in comps if everywhere else comps[:1]:
            c.path, c.Name2 = file, c.Name2.replace("old", "new")
        return True

    doc.ReplaceComponents2 = replace
    for where, name, stand in ((SW, "assembly", lambda d: d), (ta, "known_as", lambda path: path), (ta, "_keeping_configuration", lambda model: contextlib.nullcontext()),
                               (ta, "_loaded", lambda doc, path: contextlib.nullcontext(SimpleNamespace(GetConfigurationNames=lambda: ("Default",))))):
        monkeypatch.setattr(where, name, stand)
    monkeypatch.setattr(SW, "_C", SimpleNamespace(**CONSTANTS, swReplaceComponentsConfiguration_MatchName=0))
    loads[0] = False
    with pytest.raises(SwError, match="old-1 is suppressed, and SolidWorks does not load it.*Nothing was replaced"):
        ta.edit_component(components=["old-1"], action="replace", path="new.SLDPRT")
    loads[0] = True
    assert not seen and [c.state for c in comps] == [0, 2, 0]
    out = ta.edit_component(components=["old-1"], action="replace", path="new.SLDPRT")
    assert seen[0][0] != 0 and seen[0][2] == 0 and [c.state for c in comps] == [0, 2, 0]  # the other one is left alone
    assert "new-1 has its new file and is suppressed as before" in out["warning"]
    for c in comps:
        c.path, c.Name2 = str(tmp_path / "old.SLDPRT"), c.Name2.replace("new", "old")
    ta.edit_component(components=["old-1"], action="replace", path="new.SLDPRT", all_instances=True)
    assert 0 not in seen[1] and [c.state for c in comps] == [0, 2, 0] and {c.Name2 for c in comps} == {"new-1", "new-2", "new-3"}


def clearance(sw, comps, distances, clashes=(), **args):
    """The clearance check with given distances (mm) between parts and interferences (names, mm3, ignored), and the pairs it measured."""
    measured = []

    def closest(a, b):
        measured.append({a.Name2, b.Name2})
        d = distances[frozenset((a.Name2, b.Name2))]
        return (d / 1000 if d >= 0 else -1.0), (0, 0, 0), (0, 0, max(d, 0) / 1000)

    doc = sw(Doc("assembly", comps=comps))
    doc.ClosestDistance = closest
    found = [SimpleNamespace(Components=[SimpleNamespace(Name2=n) for n in names], Volume=v * 1e-9, Ignore=off) for names, v, off in clashes]
    manager = SimpleNamespace(ShowIgnoredInterferences=False, Done=lambda: None)
    manager.GetInterferences = lambda: [i for i in found if manager.ShowIgnoredInterferences or not i.Ignore] or None
    doc.InterferenceDetectionManager = manager
    return ta.interference_check(**args), measured


def test_clearances_measure_only_what_can_be_close(sw):
    arm = lambda n, x: Located(n, box=(x, 0, 0, x + 10, 10, 10))
    comps = [arm("a-1", 0), arm("b-1", 12), arm("c-1", 22), arm("Sub-1/d-1", 60), arm("Sub-1/e-1", 40), Located("Sub-1", "C:\\w\\sub.SLDASM"), arm("off-1", 0)]
    comps[-1].state = 0
    pair = lambda *names: frozenset(names)
    known = {pair("a-1", "b-1"): 2.5, pair("b-1", "c-1"): 0, pair("c-1", "Sub-1/e-1"): 8, pair("c-1", "Sub-1/d-1"): 28}
    out, measured = clearance(sw, comps, known, minimum_clearance=3)
    assert measured == [{"a-1", "b-1"}, {"b-1", "c-1"}]  # the others have boxes further apart than 3 mm
    assert out["touching"] == [["b-1", "c-1"]] and out["clearance_ok"] is False and out["interferences"] == 0
    assert out["clearances"] == [{"components": ["a-1", "b-1"], "distance_mm": 2.5, "ok": False, "nearest_points_mm": [[0, 0, 0], [0, 0, 2.5]]}]
    # named: whatever the distance, a sub-assembly by its nearest part
    out, measured = clearance(sw, comps, known, minimum_clearance=3, components=["c-1", "Sub-1"])
    assert measured == [{"c-1", "Sub-1/e-1"}] and out["clearances"][0]["between"] == ["c-1", "Sub-1/e-1"] and out["clearance_ok"] is True
    out, measured = clearance(sw, comps, known, minimum_clearance=3, components=["comp:b-1", "c-1"])
    assert out["clearances"][0]["distance_mm"] == 0 and out["clearance_ok"] is False and "touching" not in out
    out, measured = clearance(sw, comps, known, minimum_clearance=3, components=["b-1"])
    assert out["pairs"] == 4 and measured == [{"b-1", "a-1"}, {"b-1", "c-1"}]
    with pytest.raises(SwError, match="give minimum_clearance"):
        ta.interference_check(components=["b-1"])
    with pytest.raises(SwError, match="none together with a sub-assembly"):
        clearance(sw, comps, known, minimum_clearance=3, components=["Sub-1", "d-1"])
    with pytest.raises(SwError, match="off-1 has no part to measure"):
        clearance(sw, comps, known, minimum_clearance=3, components=["off-1", "a-1"])


def kit_on_a_frame():
    """A frame, and a sub-assembly of a motor that is bolted to it and a propeller 1 mm off it."""
    comps = [Located("frame-1", box=(0, 0, 0, 200, 100, 5)), Located("Kit-1", "C:\\w\\kit.SLDASM"), Located("Kit-1/motor-1", box=(0, 0, 5, 20, 20, 20)),
             Located("Kit-1/prop-1", box=(0, 0, 6, 100, 20, 8))]
    pair = lambda *names: frozenset(names)
    return comps, {pair("frame-1", "Kit-1/motor-1"): 0, pair("frame-1", "Kit-1/prop-1"): 1, pair("Kit-1/motor-1", "Kit-1/prop-1"): 0}


def test_what_touches_does_not_hide_what_comes_close(sw):
    comps, known = kit_on_a_frame()
    for args in (dict(components=["Kit-1"]), dict(treat_subassemblies_as_components=True)):
        out, _ = clearance(sw, comps, known, minimum_clearance=5, **args)
        assert out["clearance_ok"] is False and [sorted(t) for t in out["touching"]] == [["Kit-1", "frame-1"]]
        (row,) = out["clearances"]
        assert (row["distance_mm"], sorted(row["between"]), row["ok"]) == (1, ["Kit-1/prop-1", "frame-1"], False) and "interferes" not in row
        out, _ = clearance(sw, comps, known, minimum_clearance=0.5, **args)
        assert out["clearance_ok"] is True and out["clearances"] == [] and len(out["touching"]) == 1
    # the propeller cuts into the frame: the row names it, not the motor beside it that only touches
    comps[3].box, known[frozenset(("frame-1", "Kit-1/prop-1"))] = (0, 0, 4, 100, 20, 8), 0
    for names in (["Kit-1"], ["Kit-1", "frame-1"]):
        out, _ = clearance(sw, comps, known, [(["Kit-1/prop-1", "frame-1"], 12, False)], minimum_clearance=5, components=names)
        assert out["interferences"] == 1 and out["clearances"][0]["between"] == ["Kit-1/prop-1", "frame-1"] and out["clearances"][0]["interferes"] is True


def test_ignored_clashes_are_named(sw):
    comps, known = kit_on_a_frame()
    known[frozenset(("frame-1", "Kit-1/prop-1"))] = 9
    press_fit = [(["frame-1", "Kit-1/motor-1"], 12, True)]
    out, _ = clearance(sw, comps, known, press_fit, minimum_clearance=5)
    assert out["interferences"] == 0 and out["items"] == [] and out["ignored"] == [{"components": ["frame-1", "Kit-1/motor-1"], "volume_mm3": 12}]
    assert "1 more marked as ignored" in out["warning"] and out["clearance_ok"] is True  # an overlap that is meant is a contact
    out, _ = clearance(sw, comps, known, press_fit, minimum_clearance=5, components=["frame-1", "Kit-1/motor-1"])
    assert out["clearances"][0]["interferes"] is True and out["clearance_ok"] is False


def test_clearance_check_leaves_out_envelopes_and_names_missing_files(sw, tmp_path):
    # a sub-assembly can be an envelope; SolidWorks says so of the sub-assembly itself
    comps = [Located("a-1", box=(0, 0, 0, 10, 10, 10)), Located("room-1", "C:\\w\\room.SLDASM", envelope=True), Located("room-1/wall-1", box=(11, 0, 0, 12, 10, 10)),
             Located("b-1", box=(50, 0, 0, 60, 10, 10))]
    known = {frozenset(("a-1", "b-1")): 40}
    out, measured = clearance(sw, comps, known, minimum_clearance=5)
    assert out["clearance_ok"] is True and measured == [] and "warning" not in out and "file_missing" not in out
    comps.append(Located("gone-1", str(tmp_path / "gone.SLDPRT"), state=0))
    assert clearance(sw, comps, known)[0]["file_missing"] == ["gone-1"]  # also without the clearance check
    out, _ = clearance(sw, comps, known, minimum_clearance=5)
    assert out["clearance_ok"] is False and out["clearances"] == [] and "The file of gone-1 is missing" in out["warning"]
    out, _ = clearance(sw, comps, known, minimum_clearance=5, components=["a-1", "b-1"])
    assert out["clearance_ok"] is True and out["file_missing"] == ["gone-1"]  # these two are all that was asked for
    with pytest.raises(SwError, match="gone-1 has no part to measure to .its file is missing"):
        clearance(sw, comps, known, minimum_clearance=5, components=["a-1", "gone-1"])


def test_restructure_check_covers_every_instance(sw):
    comps = [Located("a-1", at=(1.5875, 0, 0)), Located("a-2", at=(50, 0, 0), state=1), Located("Kit-1", "C:\\w\\kit.SLDASM")]  # one of them lightweight
    before = ta._places(Doc("assembly", comps=comps))
    assert len(before) == 2 and not ta._moved(before, [[v + 1e-12 for v in p] for p in reversed(before)])
    comps[1] = Located("a-2", at=(50, 0, 0.1), state=1)
    assert ta._moved(before, ta._places(Doc("assembly", comps=comps))) and ta._moved(before, before[:1]) and ta._moved(before[:1], before)


def test_restructure_that_moves_components_names_no_undo(sw, monkeypatch, tmp_path):
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, audit_enabled=False)))
    monkeypatch.setattr(SW, "assembly", lambda doc: doc)
    monkeypatch.setattr(SolidWorks, "app", SimpleNamespace(GetOpenDocumentByName=lambda path: None, GetDocuments=lambda: None))
    kit, pin = Located("Kit^Top-1", str(tmp_path / "temp" / "Kit^Top.sldasm")), Located("pin-1", at=(5, 0, 0))
    kit.IsVirtual, kit.Select4 = True, lambda *a: True

    def save(path):
        Path(path).write_bytes(b"")
        kit.IsVirtual, kit.path, pin.Transform2 = False, path, Located("pin-1", at=(6, 0, 0)).Transform2
        return True

    def dissolve():
        pin.Transform2 = Located("pin-1", at=(7, 0, 0)).Transform2
        return True

    kit.SaveVirtualComponent = save
    doc = sw(Doc("assembly", comps=[kit, pin]))
    doc.DissolveSubAssembly = dissolve
    for action, says in (("save_out", "Saving out moved components. SolidWorks keeps no undo step for that.*Kit.sldasm was written and stays"), ("dissolve", "The restructure moved components. SolidWorks keeps no undo step")):
        with pytest.raises(SwError, match=says) as e:
            ta.subassembly(action=action, name="Kit")
        assert "undo it" not in str(e.value) and "close the assembly without saving, which drops other unsaved work too, or put them back with edit_component" in str(e.value)


def test_explode_steps_are_checked_before_any_is_added(sw):
    doc = Doc("assembly", comps=[Component("A-1"), Component("B-1")])
    good = {"components": ["comp:A-1"], "direction": "-Y", "distance": 40}
    plan = ta._explode_plan(doc, [good, {"components": ["B-1"], "rotate": 90, "axis": "Z"}])
    assert plan[0]["components"] == ["A-1"] and (plan[0]["direction"], plan[0]["axis"]) == ("-y", "y") and plan[1]["axis"] == "z"
    for bad, why in (({"components": ["B-1"], "direction": "up", "distance": 30}, "direction must be"), ({"components": ["C-1"], "distance": 30}, "No component named"),
                     ({"components": ["B-1"]}, "distance or a rotation"), ({"components": ["A-1", "B-1"], "radial": True, "distance": 5, "rotate": 9}, "only moves"),
                     ({"components": ["A-1"], "radial": True, "distance": 5}, "two or more components"), ({"components": ["A-1"], "rotate": 9, "axis": "w"}, "axis must be"),
                     ({"components": ["A-1"], "distance": 5, "angle": 9}, "steps.1. has no angle; it takes axis")):
        with pytest.raises(SwError, match=why):
            ta._explode_plan(doc, [good, bad])


def test_broken_mates_are_refused_or_reported(sw):
    old, new = Feature("Concentric1", "MateConcentric"), Feature("Concentric2", "MateConcentric")
    doc = Doc("assembly", [Feature("Mates", "MateGroup", subs=[old, new])])
    assert ta._check_mates(doc, ["Concentric2"], {}, "concentric") is None
    old.error, old.warning, new.error = 46, True, 47
    with pytest.raises(SwError, match="contradicts Concentric1"):
        ta._check_mates(doc, ["Concentric2"], {}, "concentric")
    new.error = 0  # the assembly was in error before, and the new mate is not part of it
    assert "already had mates in error: Concentric1" in ta._check_mates(doc, ["Concentric2"], {"Concentric1": "warning"}, "concentric")


def turned_about(axis, deg):
    """Orientation (rows are the turned axes, as SolidWorks stores it) after a turn about a unit axis."""
    c, s, (x, y, z) = math.cos(math.radians(deg)), math.sin(math.radians(deg)), axis
    k = [[0, -z, y], [z, 0, -x], [-y, x, 0]]
    m = [[(i == j) * c + (1 - c) * axis[i] * axis[j] + s * k[i][j] for j in range(3)] for i in range(3)]
    return [list(col) for col in zip(*m)]


def test_rotation_between_two_orientations():
    tilted = (2 / 7, -3 / 7, 6 / 7)
    for axis in ((0, 0, 1), (0, -1, 0), tilted):
        for deg in (0.01, 30, 90, 91, 179.99, 180):
            ang, about = ta._relative_rotation(turned_about((1, 0, 0), 25), _then(turned_about((1, 0, 0), 25), axis, deg))
            assert ang == pytest.approx(deg, abs=1e-6)
            assert about == pytest.approx(axis, abs=2e-4) or deg == 180 and about == pytest.approx([-a for a in axis], abs=2e-4)
    assert ta._relative_rotation(turned_about(tilted, 50), turned_about(tilted, 50)) == (pytest.approx(0, abs=1e-6), [0, 0, 0])


def _then(r, axis, deg):
    """Orientation r turned further about an assembly axis."""
    t = turned_about(axis, deg)
    return [[sum(row[k] * t[k][j] for k in range(3)) for j in range(3)] for row in r]


def test_turns_are_counted_whole():
    z, down = (0, 0, 1), [0, 0, -1]

    def count(*degs, axis=z): return ta._turned([turned_about(axis, d) for d in (0, *degs)])

    assert count(90) == (pytest.approx(90), [0, 0, 1], pytest.approx(90))
    assert count(90, 180, 270)[:2] == (pytest.approx(270), [0, 0, 1])  # not 90 the other way
    assert count(*range(0, 361, 45))[:2] == (pytest.approx(360), [0, 0, 1])  # not "nothing moved"
    assert count(*range(0, -1000, -50), -1000)[:2] == (pytest.approx(1000), down)
    assert count(*range(0, 181, 20))[:2] == (pytest.approx(180), [0, 0, 1])
    assert count(60, 0, -30)[:2] == (pytest.approx(30), down)  # there and back
    assert count(*(0.3 * k for k in range(1, 1300)))[0] == pytest.approx(0.3 * 1299)  # steps too small for an axis of their own
    assert count(0.4)[0] == pytest.approx(0.4) and count()[0] == 0
    assert count(150, 300, 450)[2] == pytest.approx(150)  # near half a turn a step: the caller warns
    wobble = [turned_about(z, 0), turned_about(z, 40), _then(turned_about(z, 40), (1, 0, 0), 40)]
    assert ta._turned(wobble)[0] == pytest.approx(ta._relative_rotation(wobble[0], wobble[2])[0])
    # an arm that is driven 380 deg round into a stop shakes there by 1.2 deg about other axes, and has turned about its own all the same
    into = lambda deg, *shaken: [turned_about(z, d) for d in range(0, deg + 1, 20)] + [_then(turned_about(z, deg), axis, 1.2) for axis in shaken]
    turns, axis, step = ta._swing(into(380, (1, 0, 0), (0, 1, 0), (-1, 0, 0)))
    assert axis == [0, 0, 1] and step == pytest.approx(20) and turns[-3:] == pytest.approx([380] * 3, abs=0.02)
    assert ta._turned(into(380, (1, 0, 0), (0, 1, 0)))[:2] == (pytest.approx(380, abs=0.02), [0, 0, 1])
    # what only shakes has no axis of its own, nor has what is tipped on its way
    assert ta._swing(into(0, z, (1, 0, 0), (0, 1, 0)))[1] is None and ta._swing([*into(40), _then(turned_about(z, 40), (1, 0, 0), 3)])[1] is None


def test_turns_of_a_drive_are_counted_by_its_rate():
    z = (0, 0, 1)

    def count(at, turn): return ta._swing([turned_about(z, turn(v)) for v in at], list(at))

    at = [0, 0.2, 0.5, 3.75, 7.5, *range(30, 361, 30)]
    for ratio in (1 / 40, -0.5, 4, 9, 10, -12, 24, 160):  # 30 deg a step: 12 and 24 look as if they stood still
        turns, axis, off = count(at, lambda v, r=ratio: r * v)
        assert turns == pytest.approx([ratio * v for v in at], abs=1e-6) or turns == pytest.approx([-ratio * v for v in at], abs=1e-6) and axis == [0, 0, -1]
        assert off < 40  # the very first step, which nothing foretells
    # there and back, and a leap of a slow part, which is none of its rate
    assert count([*at, 180, 0], lambda v: 10 * v)[0][-2:] == pytest.approx([1800, 0], abs=1e-6)
    assert count(at, lambda v: 0.3 * v + (70 if v > 100 else 0))[0][-1] == pytest.approx(178, abs=1e-6)
    # so fast that the first steps hide a turn, and a rate that changes too much between two positions: not sure
    assert count(at, lambda v: 1000 * v)[2] > 120 and count(at, lambda v: v * v / 20)[2] > 120


def test_motion_study_looks_often_enough():
    assert len(ta._frames([{"rpm": 60}], 1.0)) == 36 and ta._frames([{"rpm": 60}], 2.0)[-1] == 2.0
    assert len(ta._frames([{"speed": 5, "kind": "linear"}, {"rpm": -600}], 1.0)) == 72 and len(ta._frames([{"rpm": 9000}], 10)) == 400 and len(ta._frames([{"speed": 5}], 1.0)) == 24
    assert len(ta._frames([{"rpm": 60}], 1.0, gearing=16)) == 96 and len(ta._frames([], 2.0, least=40)) == 80


def study(sw, monkeypatch, angles, limits, ties=("flap-1", "wing-1"), start=0, face="face@flap-1/0,0,0", gears=(), **args):
    """motion_study of parts that turn about z by given angles (deg) at the time t, with a limit angle mate between two of them.
    A solved study shows the last of its 160 frames a second that is not after the time asked for."""
    clock = SimpleNamespace(t=0.0)
    monkeypatch.setattr(ta.motor_laws, "Interface", lambda obj, iface: SimpleNamespace(ask=lambda name, *rate: 160))

    class Turning(Located):
        @property
        def Transform2(self): return SimpleNamespace(ArrayData=[v for r in g.rotation([0, 0, angles[self.Name2](clock.t)]) for v in r] + [0, 0, 0, 1, 0, 0, 0])
        @Transform2.setter
        def Transform2(self, t): pass

    class Study:
        Name, IsActive, IsPlaying, end = "Motion Study 1", False, False, 0.0
        def Activate(self): pass
        def GetProperties(self, kind): return self
        def SetDuration(self, t): self.end = t
        def SetTime(self, t): clock.t = min(self.end, math.floor(t * 160 + 1e-9) / 160)
        def GetTime(self): return clock.t
        def CreateDefinition(self, kind): return SimpleNamespace(ConstantSpeedMotor=lambda speed: None)
        def CreateFeature(self, data): return data

        def Calculate(self):
            clock.t = self.end
            return True

    comps = {n: Turning(n, "C:\\w\\kit.SLDASM" if any(o.startswith(n + "/") for o in angles) else "C:\\w\\flap.SLDPRT") for n in angles}
    for n, c in comps.items():
        c.fixed = n == "wing-1" or "/" in n  # the first part of a sub-assembly is fixed in it
    stop = mate("LimitAngle1", "MateLimitPlanarAngleDim", 6, *((comps[n], 2) for n in ties), value=math.radians(start), limits=[math.radians(v - start) for v in limits], angle=True)
    tied = [mate(f"Gear{i}", "MateGearDim", 10, (comps[a], 2), (comps[b], 2)) for i, (a, b, _) in enumerate(gears)]
    for f, (*_, ratio) in zip(tied, gears):
        f.GetDefinition = lambda ratio=ratio: SimpleNamespace(GearRatioDenominator=ratio, GearRatioNumerator=1.0, Reverse=False)
    doc = sw(Doc("assembly", [Feature("Mates", "MateGroup", subs=[stop, *tied])], comps=list(comps.values())))
    doc.GraphicsRedraw2 = lambda: None
    doc.Extension = SimpleNamespace(GetMotionStudyManager=lambda: SimpleNamespace(CreateMotionStudy=Study, ActivateMotionStudy=lambda label: True))
    monkeypatch.setattr(g, "resolve", lambda d, ref: SimpleNamespace(obj=ref))
    monkeypatch.setattr("time.sleep", lambda s: None)
    out = ta.motion_study(motors=[{"face": face, "rpm": 60}], **args)
    assert not stop.suppressed
    return out, out["limit_mates_off"][0]


def test_angle_limits_are_watched_all_the_time(sw, monkeypatch):
    still = lambda t: 0
    swing = lambda size: lambda t: size * math.sin(2 * math.pi * t)  # looked at every 1/36 s, on the frame of 1/160 s before
    frame = lambda k: math.floor(k * 160 / 36) / 160
    out, stop = study(sw, monkeypatch, {"wing-1": still, "flap-1": swing(60)}, (-30, 30))
    assert out["results"][0]["components"] == {} and stop["turned_deg"] == [-60, 60]  # back at the start at the end
    assert stop["exceeded_at_s"] == pytest.approx(frame(4), abs=1e-4) and (stop["start"], stop["axis"]) == (0, [0, 0, 1])
    out, stop = study(sw, monkeypatch, {"wing-1": still, "flap-1": swing(29)}, (-30, 30))
    assert not {"exceeded_at_s", "possibly_exceeded_at_s"} & stop.keys() and stop["turned_deg"] == [-29, 29]
    # nothing says which way the mate counts up: 45 deg the wrong way passes 0..90, and the right way it does not
    out, stop = study(sw, monkeypatch, {"wing-1": still, "flap-1": lambda t: -45 * t}, (0, 90))
    assert "exceeded_at_s" not in stop and stop["possibly_exceeded_at_s"] == pytest.approx(frame(1), abs=1e-4) and "compare axis" in out["note"]
    out, stop = study(sw, monkeypatch, {"wing-1": still, "flap-1": lambda t: 45 * t}, (-5, 30))
    assert stop["exceeded_at_s"] == pytest.approx(frame(25), abs=1e-4) and "possibly_exceeded_at_s" not in stop and "compare axis" not in out["note"]
    # 20 deg to either side of 10 deg passes 0 whichever way it counts
    assert study(sw, monkeypatch, {"wing-1": still, "flap-1": swing(20)}, (0, 90), start=10)[1]["exceeded_at_s"] == pytest.approx(frame(22), abs=1e-4)
    # both turn on a carrier, and not against each other
    out, stop = study(sw, monkeypatch, {"rib-1": lambda t: 90 * t, "flap-1": lambda t: 90 * t}, (-30, 30), ties=("flap-1", "rib-1"))
    assert stop["turned_deg"] == [0, 0] and not {"axis", "exceeded_at_s"} & stop.keys()


def test_angle_limits_of_parts_in_sub_assemblies(sw, monkeypatch):
    turn = lambda t: 60 * t
    out, stop = study(sw, monkeypatch, {"wing-1": lambda t: 0, "Kit-1": turn, "Kit-1/skin-1": turn}, (-20, 20), ties=("Kit-1/skin-1", "wing-1"), face="face@skin-1/0,0,0", times=[0.25, 0.5])
    assert stop["components"] == ["Kit-1/skin-1", "wing-1"] and stop["exceeded_at_s"] == pytest.approx(math.floor(13 * 160 / 36) / 160, abs=1e-4)
    assert [list(r["components"]) for r in out["results"]] == [["Kit-1"]] * 2 and out["results"][1]["components"]["Kit-1"]["turned_deg"] == 30
    assert "motors[0] turned Kit-1/skin-1 by 30.0 deg in 0.5 s, not by the 180.0 deg" in out["motor_note"]
    assert "turned_note" not in out
    with pytest.raises(SwError, match="motors.0. has no reversed"):
        ta.motion_study(motors=[{"face": "face@skin-1/0,0,0", "rpm": 60, "reversed": True}])


def test_study_of_a_partner_geared_up(sw, monkeypatch):
    """At 60 rpm a wheel goes 2.25 deg on in the 1/160 s between two poses, its partner a whole turn at 1:160."""
    shown = lambda ratio: lambda t: 360 * ratio * t
    for ratio, named in ((3, False), (16, False), (60, True), (160, True)):
        out, _ = study(sw, monkeypatch, {"wing-1": lambda t: 0, "flap-1": shown(1), "rib-1": shown(-ratio)}, (-999, 999), gears=[("flap-1", "rib-1", ratio)])
        turns = {n: r["turned_deg"] for n, r in out["results"][0]["components"].items()}
        assert turns["flap-1"] == pytest.approx(360) and "motor_note" not in out, out
        if named:
            assert out["turned_note"].startswith(f"rib-1 (about {2.25 * ratio:.0f} deg from one to the next) turns too fast to count") and "motion_range" in out["turned_note"]
        else:
            assert "turned_note" not in out and turns["rib-1"] == pytest.approx(360 * ratio), out


def test_study_names_what_turns_too_fast_to_count(sw):
    """A pose every 1/16 s, as in long studies: at 60 rpm a partner geared 1:16 looks as if it stood still, and one at 1:14 as if it went back."""
    a, b, c, far = (Located(n) for n in ("a-1", "b-1", "Kit-1/c-1", "off-1"))

    def gear(name, one, two, *teeth, **more):
        f = mate(name, "MateGearDim", 10, (one, 2), (two, 2), **more)
        f.GetDefinition = lambda: SimpleNamespace(GearRatioDenominator=teeth[0], GearRatioNumerator=teeth[1], Reverse=False)
        return f

    screw, rack = mate("Screw1", "MateScrew", 17, (a, 2), (b, 2), value=0.004), mate("Rack1", "MateRackPinionDim", 13, (a, 1), (b, 2), value=0.020)
    screw.GetDefinition, rack.GetDefinition = lambda: SimpleNamespace(RevolutionType=1), lambda: SimpleNamespace(DiameterType=0)
    sw(Doc("assembly", [Feature("Mates", "MateGroup", subs=[gear("Gear1", a, b, 40, 10), gear("Gear2", b, c, 28, 8), gear("Gear3", a, far, 9, 1, suppressed=True),
                                                            mate("Lock1", "MateLock", 16, (a, 0), (b, 0)), mate("Coincident1", "MateCoincident", 0, (a, 2), (b, 2)), screw, rack])]))
    SW._C.swPinionPitchDiameter = 0
    links = ta._couplings(ta.SW.active())
    assert links == [("a-1", "b-1", "gear", 4), ("b-1", "Kit-1/c-1", "gear", 3.5), ("a-1", "b-1", "gear", 1), ("a-1", "b-1", "screw", 4), ("a-1", "b-1", "rack", pytest.approx(20 * math.pi))]

    # one that a person gave as 2 turns per mm: SolidWorks has the 2 as the value of its dimension, which is no length
    turns = mate("Screw2", "MateScrew", 17, (a, 2), (b, 2), value=2.0)
    turns.GetDefinition = lambda: SimpleNamespace(RevolutionType=0, RevolutionVal=2.0)
    sw(Doc("assembly", [Feature("Mates", "MateGroup", subs=[turns])]))
    assert ta._couplings(ta.SW.active()) == [("a-1", "b-1", "screw", 0.5)] and [ta._mate_row(f)[0][k] for f in (screw, turns) for k in ("value", "unit")] == [4, "mm", 2, "turns per unit of length"]

    def path(**laws):  # turned (deg) about z and moved (mm) along it, or along x, per frame
        spin = lambda deg, z=0.0, x=0.0: (turned_about((0, 0, 1), deg), [x / 1000, 0.0, z / 1000])
        return [{n.replace("_", "-"): spin(*(k * v for v in law)) for n, law in laws.items()} for k in range(5)]

    turns = ta._step_turns(path(a_1=(22.5,), b_1=(90,), Kit_1=(315,)), links[:2], {})  # the train by what its first wheels show
    assert turns == pytest.approx({"a-1": 22.5, "b-1": 90, "Kit-1": 315}, abs=1e-6)
    assert ta._step_turns(path(a_1=(0,), b_1=(0,)), links[:1], {"a-1": 360}) == {"a-1": 360, "b-1": 1440}  # frames a second apart, by the motor
    # a nut pushed 4 mm a frame on a lead of 4 mm: the screw seems to stand still; one at 90 deg a frame does not
    assert ta._step_turns(path(a_1=(0, 4.0), b_1=(0,)), links[3:4], {})["b-1"] == pytest.approx(360)
    assert ta._step_turns(path(a_1=(0, 1.0), b_1=(90,)), links[3:4], {}) == pytest.approx({"a-1": 0, "b-1": 90}, abs=1e-6)
    assert ta._step_turns(path(a_1=(0, 0, 62.8318530718), b_1=(0,)), links[4:], {})["b-1"] == pytest.approx(360)
    assert ta._step_turns(path(b_1=(0, 5.0)), links[3:4], {}) == {"b-1": pytest.approx(450)}  # a screw that travels in a fixed nut


def test_failed_motion_study_is_taken_out(sw):
    class Study:
        IsActive, time = True, 5.0
        def SetTime(self, t): self.time = t

    class Manager:
        def __init__(self): self.studies, self.keeps = [], False
        def GetMotionStudyNames(self): return [s.Name for s in self.studies]

        def CreateMotionStudy(self):
            self.studies.append(Study())
            self.studies[-1].Name = "Motion Study 2"
            return self.studies[-1]

        def DeleteMotionStudy(self, name):
            assert name != "Motion Study 2"  # the next study would get its name and stand still
            if not self.keeps:
                self.studies = [s for s in self.studies if s.Name != name]
            return not self.keeps

        def ActivateMotionStudy(self, label):
            self.studies[-1].IsActive = False
            return True

    def build(st, length): raise SwError("motors[0]: no motor on that face.")

    manager = Manager()
    with pytest.raises(SwError, match="no motor on that face.$"):
        ta._run_study(None, manager, build, None, [], {}, 1.0, None, [], [{"rpm": 60}], {})
    assert not manager.studies
    manager.keeps = True
    with pytest.raises(SwError, match="Motion Study 2 failed is left in the assembly: delete it in SolidWorks.$"):
        ta._run_study(None, manager, build, None, [], {}, 1.0, None, [], [{"rpm": 60}], {})
    assert not manager.studies[0].IsActive and manager.studies[0].time == 0


# ------------------------------------------------------------------------------------------------ design guide


def test_guide_recipe_agrees_with_its_own_rules():
    text = GUIDES["multirotor"].split("RECIPE")[1]
    motor = tuple(float(v) for v in re.search(r"Motors at \(\+-(\d+), \+-(\d+)\)", text).groups())
    body = tuple(float(v) for v in re.search(r"corner2:\[(\d+),(\d+)\]", text).groups())
    assert motor[1] > motor[0] and 2 * motor[0] >= 127 + 6  # longer front-back than side-side, and the propellers clear each other
    assert math.dist(motor, body) >= 63.5 + 5  # the body stays clear of the propeller discs
    assert float(re.search(r"polygon sides 6 radius ([\d.]+)", text).group(1)) * math.sqrt(3) == pytest.approx(5.5, abs=0.01)
    assert "Helicoil" not in GUIDES["fasteners"] and "6061-T6 cracks at that radius" in GUIDES["sheet_metal"]
