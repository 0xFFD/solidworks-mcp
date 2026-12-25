"""Weld beads as far as they run without SolidWorks. The stand-in is a part in inches and pounds that keeps beads the way
SolidWorks was seen to: in folders by their size, each bead with the pieces of edge it lies on."""

from __future__ import annotations

import copy
import math
from pathlib import Path

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest
from test_sheetx import Obj, _tree

from solidworks_mcp import com, registry
from solidworks_mcp import tools_drawing as td
from solidworks_mcp import tools_weldment as tw
from solidworks_mcp.com import SW
from solidworks_mcp.config import Settings
from solidworks_mcp.errors import SwError

INCH, POUND = 0.0254, 0.45359237
# where a web of 80 x 6 stands on a plate: the lines along its four sides, mm
LINES = {"side": ([-40, 0, 3], [40, 0, 3]), "back": ([-40, 0, -3], [40, 0, -3]), "end": ([40, 0, -3], [40, 0, 3]), "far end": ([-40, 0, -3], [-40, 0, 3])}
ACROSS = {"side": "back", "back": "side", "end": "far end", "far end": "end"}


class _Piece:
    """A straight edge between two points in metres."""

    def __init__(self, a, b):
        self.a, self.b = a, b
        self.long = math.dist(a, b)

    def at(self, k: float) -> list[float]:
        return [p + (q - p) * k for p, q in zip(self.a, self.b)]

    def GetClosestPointOn(self, *p):
        d = [y - x for x, y in zip(self.a, self.b)]
        k = sum((c - x) * v for c, x, v in zip(p, self.a, d)) / self.long**2
        return (*self.at(max(0.0, min(1.0, k))), 0.0, 0.0)


class _Data:
    """ICosmeticWeldBeadFeatureData: a copy of the bead's settings, which only ModifyDefinition gives back to it."""

    Side, FromToLength, FromToStartPoint, FromToWeldLength, FromToReverse = 1, False, 0.0, 0.0, False
    refused = False
    IntermittentWeld, GapOrPitch, IntermittentWeldLength, Pitch, Staggered = False, True, 0.0, 0.0, False

    def __init__(self, froms, tos, size):
        self.froms, self.tos, self.BeadSize = froms, tos, size

    AccessSelections = ReleaseSelectionAccess = lambda self, *_: True  # noqa: E731
    GetEntitiesWeldFrom = lambda self: (tuple(self.froms), 2) if self.tos else ((), 0)  # noqa: E731
    GetEntitiesWeldPath = lambda self: None if self.tos else tuple(self.froms)  # noqa: E731

    def GetReferenceEdges(self):
        labels = [f.label for f in self.froms]
        labels = {1: labels, 2: labels + [ACROSS[n] for n in labels], 3: list(LINES)}[self.Side]
        whole = [_Piece(*([c / 1000 for c in p] for p in LINES[n])) for n in labels]
        if self.FromToLength:
            return tuple(_Piece(e.at(self.FromToStartPoint / e.long), e.at((self.FromToStartPoint + self.FromToWeldLength) / e.long)) for e in whole)
        if self.IntermittentWeld:
            return tuple(_Piece(e.at(x / e.long), e.at(min(1.0, (x + self.IntermittentWeldLength) / e.long))) for e in whole for x in [k * self.Pitch for k in range(math.ceil(e.long / self.Pitch))])
        return tuple(whole)


@pytest.fixture
def tee(monkeypatch):
    material, units, beads, folders = {"name": "AISI 304", "density": 8000.0}, {"length": INCH, "mass": 4}, [], {}

    class Folder:
        Material = Process = "<Not Specified>"
        MassPerUnitLength = 1.0

    web, plate = (Obj(Name=n, GetMaterialPropertyName=lambda config: ("", "")) for n in ("Web", "Plate"))
    corner = Obj()
    there, configs = [web, plate], ["Default"]
    rims = {"side": [corner], "end": [corner], "back": [Obj()], "far end": [Obj()]}
    faces = {n: Obj(label=n, GetBody=lambda: web, GetEdges=lambda n=n: rims[n], gap=0.0) for n in LINES} | {"plate": Obj(label="plate", GetBody=lambda: plate, GetEdges=lambda: [], gap=0.0)}

    def insert(mode, froms, tos, size):
        if tos is not None and froms[0].GetBody() is tos[0].GetBody():
            return None
        n = max([b.id for b in beads], default=0) + 1
        bead = Obj(id=n, Name=f"Weld Bead{n}", GetID=lambda: n, data=_Data(froms, tos or [], size), off=False, IsSuppressed=lambda: bead.off)
        bead.GetDefinition = lambda: copy.copy(bead.data)
        bead.ModifyDefinition = lambda data, doc, comp: not data.refused and (setattr(bead, "data", data) or True)
        beads.append(bead)
        folders.setdefault(size, Folder())
        return (bead,)

    def tree(doc):
        for size in [s for s in folders if s not in {b.data.BeadSize for b in beads}]:
            del folders[size]  # an empty folder is gone, with what it was told
        yield Obj(GetTypeName2=lambda: "CosmeticWeldCutList", subs=[Obj(GetSpecificFeature2=lambda f=f: f, subs=[b for b in beads if b.data.BeadSize == s]) for s, f in folders.items()])

    ext = Obj(GetUserPreferenceInteger=lambda which, option: units["mass"])
    doc = Obj(Extension=ext, ClearSelection2=lambda every: None, SketchManager=Obj(ActiveSketch=None), FeatureManager=Obj(InsertCosmeticWeldBead2=insert),
              ClosestDistance=lambda a, b: (a.gap, None, None), GetMaterialPropertyName2=lambda config: (material["name"] if config != "Light" else "6061 Alloy", ""), GetConfigurationNames=lambda: configs,
              ConfigurationManager=Obj(ActiveConfiguration=Obj(Name="Default")), GetUserUnit=lambda kind: Obj(ConvertToSystemValue=lambda text, _: (True, float(text) * units["length"])))
    monkeypatch.setattr(com.SolidWorks, "cast", lambda self, obj, iface: obj)
    monkeypatch.setattr(com.SolidWorks, "cast_all", lambda self, objs, iface: list(objs or []))
    monkeypatch.setattr(com.SolidWorks, "try_cast", lambda self, obj, iface: obj if hasattr(obj, "GetBody") else None)  # a sketch is neither face nor edge
    monkeypatch.setattr(com.SolidWorks, "app", Obj(IsSame=lambda a, b: int(a is b)))
    monkeypatch.setattr(com.SolidWorks, "active", lambda self, kind=None: doc)
    monkeypatch.setattr(SW, "_C", Obj(swLengthUnit=0, swUnitsMassPropMass=259, swUnitsMassPropMass_Milligrams=1, swUnitsMassPropMass_Grams=2, swUnitsMassPropMass_Kilograms=3, swUnitsMassPropMass_Pounds=4, swCosmeticWeldBeadMode_WeldPath=1, swCosmeticWeldBeadMode_WeldGeometry=0,
                                      swCosmeticWeldBeadSide_selection=1, swCosmeticWeldBeadSide_bothSides=2, swCosmeticWeldBeadSide_allAround=3))
    monkeypatch.setattr(tw, "_dispatch_array", list)
    monkeypatch.setattr(tw, "_sub_features", lambda feat: feat.subs)
    monkeypatch.setattr(tw, "_mass_of", lambda doc, bodies: Obj(Density=getattr(bodies[0], "density", material["density"])))
    monkeypatch.setattr(tw, "_discard", lambda doc, bead: beads.remove(bead))
    monkeypatch.setattr(tw.g, "iter_features", tree)
    monkeypatch.setattr(tw.g, "edge_length", lambda edge: edge.long)
    monkeypatch.setattr(tw, "_along", lambda edge, percent: edge.at(percent / 100))
    monkeypatch.setattr(tw.g, "bodies", lambda doc, hidden=False: list(there))
    monkeypatch.setattr(tw.g, "resolve", lambda doc, ref: Obj(kind=ref.split("@")[0], label=ref, obj=faces[ref.split("@")[1]], select=lambda doc, mark: None))
    return Obj(beads=beads, faces=faces, material=material, units=units, folders=folders, there=there, configs=configs)


SIDE = dict(faces=["face@side"], to=["face@plate"])


def test_beads_are_counted_and_weighed_by_their_size(tee):
    """A flat fillet of 5 has 12.5 mm2, and steel of 8 g/cm3 makes that 0.1 kg to the metre."""
    out = tw.weld_bead(size=5, **SIDE)
    assert out == {"features": ["Weld Bead1"], "size_mm": 5, "length_mm": 80.0,
                   "welds": [{"size_mm": 5.0, "beads": 1, "length_mm": 80.0, "section_mm2": 12.5, "mass_kg": 0.008, "features": ["Weld Bead1"]}]}
    out = tw.weld_bead(size=5, faces=["face@back"], to=["face@plate"], intermittent=[10, 35], filler="ER308L", process="TIG 141")
    assert out["length_mm"] == 30.0 and out["welds"][0] | {"features": 0} == {"size_mm": 5.0, "beads": 2, "length_mm": 110.0, "section_mm2": 12.5, "mass_kg": 0.011,
                                                                              "filler": "ER308L", "process": "TIG 141", "features": 0}
    # both ends of the web: they do not hang together, so there are two beads, and what they weigh was given
    out = tw.weld_bead(size=3, faces=["face@end", "face@far end"], to=["face@plate"], section=6)
    assert out["features"] == ["Weld Bead3", "Weld Bead4"] and out["length_mm"] == 12.0
    assert [(w["size_mm"], w["length_mm"], w["mass_kg"]) for w in tw._welds(SW.active("part"))] == [(3.0, 12.0, pytest.approx(0.00058)), (5.0, 110.0, 0.011)]
    assert tee.folders[0.003].MassPerUnitLength == pytest.approx(6e-6 * 8000 / POUND * INCH)  # pounds to the inch
    tee.beads[3].off = True
    assert tw._welds(SW.active("part"))[0]["beads"] == 1


def test_the_mass_follows_the_material_and_the_units(tee):
    """What SolidWorks is told of the weight of a length is a bare number. A flat fillet does without one; a section that was
    given is told again with a new material and new units; and a number typed into SolidWorks shows in the section when it has gone wrong."""
    doc = SW.active("part")
    tw.weld_bead(size=5, **SIDE)
    tw.weld_bead(size=3, faces=["face@back"], to=["face@plate"], length=20, section=6)
    with tw.weld_sections_kept(doc):
        tee.material["density"] = 2700.0
    three, five = tw._welds(doc)
    assert (five["section_mm2"], five["mass_kg"], three["section_mm2"], three["mass_kg"]) == (12.5, 0.0027, 6, 0.00032)  # 80 x 12.5 x 2.7e-6, 20 x 6 x 2.7e-6
    with tw.weld_sections_kept(doc):
        tee.units.update(length=0.001, mass=2)
    assert tw._welds(doc) == [three, five] and tee.folders[0.003].MassPerUnitLength == pytest.approx(6 * 2.7e-3) and tee.folders[0.005].MassPerUnitLength == 1.0  # g/mm
    tee.units.update(length=INCH, mass=4)  # 0.0162 g/mm read as lb/in
    three, five = tw._welds(doc)
    assert five["mass_kg"] == 0.0027 and three["section_mm2"] == pytest.approx(6 * POUND / INCH, abs=0.01) and "does not fit a bead of 3 mm" in three["note"]


def test_each_bead_weighs_by_its_own_body_and_one_without_a_face_by_the_others(tee):
    tw.weld_bead(size=5, **SIDE)
    tee.faces["end"].GetBody = lambda: Obj(Name="Tab", density=2700.0, GetMaterialPropertyName=lambda config: ("6061 Alloy", ""))
    assert tw.weld_bead(size=5, faces=["face@end"], to=["face@plate"])["welds"][0]["mass_kg"] == 0.0082  # 80 x 12.5 x 8e-6 and 6 x 12.5 x 2.7e-6
    for lost in ((None,), (Obj(),)):  # what it lay on is gone; it follows a sketch
        tee.beads[1].data.froms = lost
        tee.beads[1].data.GetReferenceEdges = lambda: ()
        assert tw._welds(SW.active("part"))[0] | {"features": 0} == {
            "size_mm": 5.0, "beads": 1, "length_mm": 80.0, "section_mm2": 12.5, "mass_kg": 0.008, "features": 0,
            "note": "What Weld Bead2 lay on is gone: delete it (feature_action action='delete') and weld the joint again."}
        assert tw.weld_bead(size=3, faces=["face@back"], to=["face@plate"])["length_mm"] == 80
        tee.beads.pop()
    tee.beads.pop(0)
    assert "mass_kg" not in tw._welds(SW.active("part"))[0]


def _with_tab(tee):
    """The end of the web is that of a tab, which has aluminium of its own in a part of steel."""
    tab = Obj(Name="Tab", density=2700.0, GetMaterialPropertyName=lambda config: ("6061 Alloy", ""))
    tee.faces["end"].GetBody = lambda: tab
    tee.there.append(tab)


def _without(bead):
    """Its piece is suppressed: the bead as well, and it does not tell what it lies on. Returns what brings it back."""
    froms, bead.data.froms, bead.off = bead.data.froms, [None], True

    def back():
        bead.data.froms, bead.off = froms, False

    return back


@pytest.mark.parametrize("first", ["side", "end"])
def test_a_section_on_two_metals_does_not_go_by_the_beads_that_are_there(tee, first):
    """The folder of a size has one mass per length for beads on steel and on aluminium, and keeps it when one of them goes."""
    _with_tab(tee)
    doc, then = SW.active("part"), "end" if first == "side" else "side"
    tw.weld_bead(size=5, faces=[f"face@{first}"], to=["face@plate"])
    row = tw.weld_bead(size=5, faces=[f"face@{then}"], to=["face@plate"], section=18)["welds"][0]
    assert (row["section_mm2"], row["mass_kg"]) == (18, 0.01181)  # 18 x (80 x 8 + 6 x 2.7) e-6
    alone = {"end": 0.00029, "side": 0.01152}
    tee.beads[0].off = True
    assert (row := tw._welds(doc)[0])["section_mm2"] == 18 and row["mass_kg"] == alone[then]
    with tw.weld_sections_kept(doc):
        tee.material["density"] = 4430.0
    assert tw._welds(doc)[0]["section_mm2"] == 18
    tee.beads[0].off = False
    back = _without(tee.beads[0])
    with tw.weld_sections_kept(doc):
        tee.material["density"] = 8000.0
    back()
    assert tw._welds(doc)[0]["mass_kg"] == 0.01181
    tee.beads.pop(0)
    assert (row := tw._welds(doc)[0])["section_mm2"] == 18 and row["mass_kg"] == alone[then]


def test_a_section_on_a_body_of_its_own_metal_outlives_another_material_of_the_part(tee):
    _with_tab(tee)
    doc = SW.active("part")
    tw.weld_bead(size=5, faces=["face@end"], to=["face@plate"], section=18)
    back = _without(tee.beads[0])
    tab = tee.there.pop()
    with tw.weld_sections_kept(doc):
        tee.material.update(name="Titanium", density=4430.0)
    tee.there.append(tab)
    back()
    assert (row := tw._welds(doc)[0])["section_mm2"] == 18 and row["mass_kg"] == 0.00029
    tee.material["name"] = ""  # the part has none: by the body that is there
    tee.beads.clear()
    assert tw.weld_bead(size=4, faces=["face@end"], to=["face@plate"], section=10)["welds"][0]["section_mm2"] == 10
    assert tee.folders[0.004].MassPerUnitLength == pytest.approx(10e-6 * 2700 / POUND * INCH)


def test_a_section_outlives_a_change_while_its_beads_are_suppressed(tee):
    """Without its piece a bead is suppressed and does not tell what it lies on, and its folder still holds the number."""
    doc = SW.active("part")
    tee.there.insert(0, Obj(density=1.0, GetMaterialPropertyName=lambda config: ("Lead", "")))
    tw.weld_bead(size=3, section=6, **SIDE)
    back = _without(tee.beads[0])
    with tw.weld_sections_kept(doc):
        tee.material.update(name="6061 Alloy", density=2700.0)
    with tw.weld_sections_kept(doc):
        tee.units.update(length=0.001, mass=2)
    back()
    assert (row := tw._welds(doc)[0])["section_mm2"] == 6 and row["mass_kg"] == 0.0013 and "note" not in row
    _without(tee.beads[0])  # without a material before or after, the number is only given in the new units
    tee.material["name"] = ""
    with tw.weld_sections_kept(doc):
        tee.units.update(length=0.001, mass=3)
    assert tee.folders[0.003].MassPerUnitLength == pytest.approx(6e-6 * 2700 / 1000)


def test_a_section_in_a_part_of_two_metals_says_for_which_it_holds(tee):
    tw.weld_bead(size=3, section=6, **SIDE)
    tee.configs.append("Bare")
    assert "note" not in tw._welds(SW.active("part"))[0]
    tee.configs.append("Light")
    note = tw._welds(SW.active("part"))[0]["note"]
    assert "one mass per length for all configurations" in note and "(Default: AISI 304, Bare: AISI 304, Light: 6061 Alloy)" in note
    assert "note" not in tw.weld_bead(size=5, faces=["face@back"], to=["face@plate"])["welds"][1]  # a flat fillet is worked out for each


def test_a_section_that_comes_to_the_number_solidworks_starts_with(tee):
    tee.units.update(length=0.001, mass=2)
    row = tw.weld_bead(size=12, section=125, **SIDE)["welds"][0]  # 125e-6 x 8000 = 1 kg/m = 1 g/mm
    assert (row["section_mm2"], row["mass_kg"]) == (125, 0.08) and tee.folders[0.012].MassPerUnitLength != 1.0
    tee.beads.clear()
    tw.weld_bead(size=12, section=62.5, **SIDE)
    with tw.weld_sections_kept(SW.active("part")):
        tee.material["density"] = 16000.0
    assert tw._welds(SW.active("part"))[0]["section_mm2"] == 62.5


def test_a_section_that_six_decimals_change_is_told(tee):
    class Rounds:
        Material = Process = "<Not Specified>"
        MassPerUnitLength = 1.0

        def __setattr__(self, k, v):
            super().__setattr__(k, round(v, 6) if k == "MassPerUnitLength" else v)

    tee.units.update(length=0.001, mass=3)  # kilograms to the millimetre
    tee.material["density"] = 2700.0
    tw.weld_bead(size=2, **SIDE)
    tee.folders[0.002] = Rounds()
    out = tw.weld_bead(size=2, faces=["face@back"], to=["face@plate"], section=2)
    assert out["welds"][0]["section_mm2"] == 1.85 and "makes 1.85 mm2 of the section of 2 mm2" in out["note"]
    tee.units["mass"] = 2
    assert "note" not in tw.weld_bead(size=2, faces=["face@end"], to=["face@plate"], section=2)


def test_beads_in_the_cut_list_and_its_files(tee, monkeypatch, tmp_path: Path):
    monkeypatch.setattr(registry, "APP", registry.App(Settings(workspace=tmp_path, audit_enabled=False)))
    monkeypatch.setattr(tw, "checked_marking", lambda doc: "")
    items: list = []
    monkeypatch.setattr(tw, "_cut_list", lambda doc, stock: items)
    with pytest.raises(SwError, match="no weldment cut list; add members"):
        tw.cut_list()
    tw.weld_bead(size=5, filler="ER308L", **SIDE)
    for name in ("a.csv", "a_welds.csv"):
        (tmp_path / name).write_text("older")
    out = tw.cut_list(save_as="a.csv")  # two bodies that are no weldment: their beads, and nothing said of how many plates there are
    assert set(out) == {"items", "welds", "note", "saved", "replaced"} and "in no weldment cut list" in out["note"]
    assert out["replaced"] == ["a_welds.csv"] and (tmp_path / "a.csv").read_text() == "older"
    assert (tmp_path / "a_welds.csv").read_text(encoding="utf-8-sig").splitlines() == ["size_mm,beads,length_mm,section_mm2,mass_kg,filler,process", "5,1,80,12.5,0.008,ER308L,"]
    with pytest.raises(SwError, match="nothing to saw"):
        tw.cut_list(stock_length=6000)
    items.append({"item": "Item1", "quantity": 1, "size_mm": [80.0, 30.0, 6.0], "material": "AISI 304", "mass_kg": 0.115})
    out = tw.cut_list(save_as="a.csv")
    assert [Path(p).name for p in out["saved"]] == ["a.csv", "a_welds.csv"] and out["plates"] == 1 and "note" not in out


def test_what_solidworks_does_not_keep_of_a_folder_is_said(tee):
    class Deaf:
        Material, Process, MassPerUnitLength = "<Not Specified>", "<Not Specified>", 1.0

        def __setattr__(self, k, v):
            pass

    tw.weld_bead(size=5, **SIDE)
    tee.folders[0.005] = Deaf()
    with pytest.raises(SwError, match="did not keep Material = ER308L"):
        tw.weld_bead(size=5, faces=["face@back"], to=["face@plate"], filler="ER308L")
    assert [b.Name for b in tee.beads] == ["Weld Bead1"]

    class Trims:  # takes the section, and another text than it was given
        Material, Process, MassPerUnitLength = "ER70S-6", "<Not Specified>", 0.25

        def __setattr__(self, k, v):
            super().__setattr__(k, v.strip() if isinstance(v, str) else v)

    kept = tee.folders[0.005] = Trims()
    with pytest.raises(SwError, match="did not keep Material"):
        tw.weld_bead(size=5, faces=["face@back"], to=["face@plate"], section=20, filler="ER308L ")
    assert (kept.MassPerUnitLength, kept.Material, kept.Process) == (0.25, "ER70S-6", "<Not Specified>")  # as the bead that stays had them


def test_one_bead_round_a_corner_and_parts_of_a_joint(tee):
    for how, long in ((dict(faces=["face@side", "face@end"]), 86), (dict(side="both_sides"), 160), (dict(side="all_around"), 172), (dict(length=30, start=10), 30), (dict(length=30, side="both_sides"), 60)):
        out = tw.weld_bead(size=5, **SIDE | how)
        assert out["length_mm"] == long and len(out["features"]) == 1, how
        tee.beads.clear()
    assert tw.weld_bead(size=5, edges=["edge@side", "edge@end"])["length_mm"] == 86


def test_without_a_material_the_mass_is_not_made_up(tee):
    tee.material["name"] = ""
    out = tw.weld_bead(size=5, **SIDE)
    assert "mass_kg" not in out["welds"][0] and "set_material, then cut_list" in out["note"] and tee.folders[0.005].MassPerUnitLength == 1.0
    with pytest.raises(SwError, match="no material yet"):
        tw.weld_bead(size=5, faces=["face@back"], to=["face@plate"], section=12)
    assert len(tee.beads) == 1
    tee.material["name"] = "AISI 304"
    assert tw._welds(SW.active("part"))[0]["mass_kg"] == 0.008


def test_beads_that_are_refused(tee, monkeypatch):
    tw.weld_bead(size=3, faces=["face@back"], to=["face@plate"], length=20)
    tee.faces["end"].gap = 0.007
    for how, said in ((dict(length=30, start=60), r"joint is 80 mm long, so a bead of 30 mm does not fit 60 mm from its end"), (dict(to=["face@end"]), "both on Web"), (dict(faces=["face@end"]), "7 mm away"), (dict(to=None), "Give faces of one piece and to"),
                      (dict(edges=["edge@end"]), "Give faces of one piece and to"), (dict(faces=["edge@side"]), "edge@side is not a face"), (dict(start=5), "go with length"),
                      (dict(length=5, side="all_around"), "length is for"), (dict(staggered=True), "staggered is for"), (dict(intermittent=[20, 20]), "longer than the piece")):
        with pytest.raises(SwError, match=said):
            tw.weld_bead(size=5, **SIDE | how)
    assert [b.Name for b in tee.beads] == ["Weld Bead1"]
    monkeypatch.setattr(_Data, "refused", True)  # a web that overhangs its plate: SolidWorks does not take it
    with pytest.raises(SwError, match="did not take side='all_around' with intermittent for this bead. Right round a piece needs all of its outline"):
        tw.weld_bead(size=5, side="all_around", intermittent=[10, 20], **SIDE)


def test_a_joint_is_welded_once(tee):
    tw.weld_bead(size=5, **SIDE)
    with pytest.raises(SwError, match="Weld Bead1 lies along face@side already"):
        tw.weld_bead(size=3, **SIDE)
    tw.weld_bead(size=5, faces=["face@back"], to=["face@plate"], length=20)  # a part of the other side, which leaves room for another part
    tw.weld_bead(size=5, faces=["face@back"], to=["face@plate"], length=20, start=60)
    with pytest.raises(SwError, match="Weld Bead2 lies along face@back already, or along a part of it"):
        tw.weld_bead(size=5, faces=["face@back"], to=["face@plate"])
    with pytest.raises(SwError, match="lies along edge@back already"):  # the same by its edge; and what is in the way is a small part of it
        tw.weld_bead(size=5, edges=["edge@back"], length=10, start=5)
    assert len(tee.beads) == 3 and tw.weld_bead(size=5, faces=["face@end", "face@far end"], to=["face@plate"])["length_mm"] == 12
    tee.beads.clear()
    with pytest.raises(SwError, match="side='both_sides' of the faces before it welds the joint along face@back as well. Give the faces of one side only"):
        tw.weld_bead(size=5, faces=["face@side", "face@back"], to=["face@plate"], side="both_sides")
    assert not tee.beads


def test_a_weld_table_belongs_to_a_part_with_beads(monkeypatch):
    monkeypatch.setattr(com.SolidWorks, "cast", lambda self, obj, iface: obj)
    monkeypatch.setattr(com.SolidWorks, "cast_all", lambda self, objs, iface: list(objs or []))
    monkeypatch.setattr(td, "_table_template", lambda name: name)
    table = lambda name: Obj(GetAnnotation=lambda: Obj(GetName=lambda: name))  # noqa: E731
    tables, asked = [table("DetailItem1")], []
    drawing = Obj(GetFirstView=lambda: Obj(GetTableAnnotations=lambda: tuple(tables)))
    bead = Obj(Name="Weld Bead1", off=False, side=1, pieces=False, IsSuppressed2=lambda where, names: (bead.off,), GetDefinition=lambda: Obj(Side=bead.side, IntermittentWeld=bead.pieces))
    monkeypatch.setattr(SW, "_C", Obj(swSpecifyConfiguration=3, swCosmeticWeldBeadSide_bothSides=2))
    monkeypatch.setattr(tw, "_bead_folders", lambda model: [(None, [bead])] if model.FirstFeature().Name == "Weld Folder" else [])
    view = Obj(Name="Drawing View1", ReferencedConfiguration="Default", ReferencedDocument=_tree(("Weld Folder", "CosmeticWeldCutList")),
               InsertWeldTable=lambda *a: asked.append(a) or tables.append(table(f"DetailItem{len(tables) + 1}")) or True)
    made: list = []
    out: dict = {}
    assert td._weld_table(drawing, (False, 0.1, 0.2, 1), view, None, out, made) is tables[1] and made[0].GetName() == "DetailItem2" and not out
    assert asked == [(False, False, False, 0.1, 0.2, 1, "Default", "weldtable-standard.sldwldtbt")]
    bead.side = 2
    td._weld_table(drawing, (False, 0.1, 0.2, 1), view, None, out, made)
    assert "both sides together (Weld Bead1): count one of them" in out["note"]
    bead.pieces = True
    td._weld_table(drawing, (False, 0.1, 0.2, 1), view, None, out, made)
    assert "the pieces of each side (Weld Bead1): both count. cut_list" in out["note"] and "count one" not in out["note"]
    view.InsertWeldTable = lambda *a: True  # it says so, and there is no table
    with pytest.raises(SwError, match="could not insert the weld table for Drawing View1"):
        td._weld_table(drawing, (False, 0.1, 0.2, 1), view, None, out, made)
    bead.off = True
    with pytest.raises(SwError, match="those of Default are suppressed"):
        td._weld_table(drawing, (False, 0.1, 0.2, 1), view, None, out, made)
    view.ReferencedDocument = _tree(("Boss1", "Boss"))
    with pytest.raises(SwError, match="needs a view of a part with weld beads"):
        td._weld_table(drawing, (False, 0.1, 0.2, 1), view, None, out, made)
