"""Assemblies, inspection and tolerance stacks: what can be checked without SolidWorks, with small fakes for its objects."""

from __future__ import annotations

import math
import re
from types import SimpleNamespace

import pytest

from solidworks_mcp import geometry as g
from solidworks_mcp import registry, shapes
from solidworks_mcp import tools_assembly as ta
from solidworks_mcp import tools_inspect as ti
from solidworks_mcp.com import SW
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
}


@pytest.fixture
def sw(monkeypatch):
    """SW without SolidWorks: fakes are passed through as they are. Set `doc` on it to make a fake document active."""
    monkeypatch.setattr(SW, "_C", SimpleNamespace(**CONSTANTS))
    monkeypatch.setattr(SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(SW, "rebuild", lambda doc: doc.rebuilt.append(1) or True)
    monkeypatch.setattr(ti, "_name_array", list)
    monkeypatch.setattr(ta, "_dispatch_array", list)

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
    with pytest.raises(SwError, match="tried to connect"):  # without a file it goes on to SolidWorks
        tool()


# ------------------------------------------------------------------------------------------------ assemblies


def test_limit_mate_starts_inside_its_limits():
    assert ta._start_value(None, 5, 20, "distance") == 5 and ta._start_value(None, -20, -5, "angle") == -5 and ta._start_value(None, -20, 20, "angle") == 0
    assert ta._start_value(12, 5, 20, "distance") == 12
    with pytest.raises(SwError, match="distance 0 is outside the limits 5 to 20"):
        ta._start_value(0, 5, 20, "distance")


class Component:
    def __init__(self, name, path="C:\\w\\bolt.SLDPRT", config="Default", state=2, mass=0.1, material="", excluded=False, envelope=False, props=None):
        self.Name2, self.path, self.ReferencedConfiguration, self.state, self.mass = name, path, config, state, mass
        self.ExcludeFromBOM, self.envelope = excluded, envelope
        props = props or {}
        manager = lambda cfg: SimpleNamespace(Get6=lambda field, cached: (0, "", props.get((cfg, field), ""), True, False))
        self.model = SimpleNamespace(GetMaterialPropertyName2=lambda cfg: (material, "db"), Extension=SimpleNamespace(CustomPropertyManager=manager))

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
             Component("bolt-9", state=0)]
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


def test_explode_steps_are_checked_before_any_is_added(sw):
    doc = Doc("assembly", comps=[Component("A-1"), Component("B-1")])
    good = {"components": ["comp:A-1"], "direction": "-Y", "distance": 40}
    plan = ta._explode_plan(doc, [good, {"components": ["B-1"], "rotate": 90, "axis": "Z"}])
    assert plan[0]["components"] == ["A-1"] and (plan[0]["direction"], plan[0]["axis"]) == ("-y", "y") and plan[1]["axis"] == "z"
    for bad, why in (({"components": ["B-1"], "direction": "up", "distance": 30}, "direction must be"), ({"components": ["C-1"], "distance": 30}, "No component named"),
                     ({"components": ["B-1"]}, "distance or a rotation"), ({"components": ["A-1", "B-1"], "radial": True, "distance": 5, "rotate": 9}, "only moves"),
                     ({"components": ["A-1"], "radial": True, "distance": 5}, "two or more components"), ({"components": ["A-1"], "rotate": 9, "axis": "w"}, "axis must be")):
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


def test_motion_study_looks_often_enough():
    assert len(ta._frames([{"rpm": 60}], 1.0)) == 36 and ta._frames([{"rpm": 60}], 2.0)[-1] == 2.0
    assert len(ta._frames([{"speed": 5, "kind": "linear"}, {"rpm": -600}], 1.0)) == 72 and len(ta._frames([{"rpm": 9000}], 10)) == 400 and len(ta._frames([{"speed": 5}], 1.0)) == 24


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
        ta._run_study(None, manager, build, None, [], {}, 1.0, None, [], [{"rpm": 60}])
    assert not manager.studies
    manager.keeps = True
    with pytest.raises(SwError, match="Motion Study 2 failed is left in the assembly: delete it in SolidWorks.$"):
        ta._run_study(None, manager, build, None, [], {}, 1.0, None, [], [{"rpm": 60}])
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
