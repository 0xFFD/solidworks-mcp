"""The conversion of a whole import without SolidWorks: a FeatureWorks that answers as the real one was seen to, the shape as proof,
and the way back when it is another one."""

import itertools
import math
import re
from types import SimpleNamespace

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest
import pywintypes
from test_features import FakeSW, refuses

from solidworks_mcp import featureworks as fw
from solidworks_mcp import registry, tools_doc, tools_drawing, tools_features, tools_inspect, tools_select, tools_sketch
from solidworks_mcp import tools_convert as tc
from solidworks_mcp.errors import SwError

TOP, FLOOR, BORE = ("plane", [[0.0, 0.012, 0.0]], [0.0, 1.0, 0.0], []), ("plane", [[0.0, 0.0, 0.0]], [0.0, -1.0, 0.0], []), ("cylinder", [[0.01, 0.0, 0.0]], [0.0, 1.0, 0.0], [0.004, 1.0])
SURFACES = [TOP, FLOOR, BORE]
FEATURES = [("Plane1", "RefPlane"), ("Sketch1", "ProfileFeature"), ("Boss-Extrude1", "Extrusion"), ("#10 Clearance Hole1", "HoleWzd"), ("Fillet1", "Fillet")]


class Face:
    """A face at one place on its surface, or a free-form one through several points."""

    def __init__(self, surface, *at, area=1.0):
        self.surface, self.at, self.MaterialPropertyValues, self.GetArea = surface, at or surface[1], None, lambda: area

    def GetClosestPointOn(self, *p):
        return min(self.at, key=lambda q: math.dist(p, q))

    def GetTessTriangles(self, whole):
        return [v for p in self.at for v in [p[0] - 1e-6, p[1], p[2], p[0] + 1e-6, p[1] - 1e-6, p[2], p[0], p[1] + 1e-6, p[2]]]


def faces(*surfaces):
    """A face on each; two that lie on one surface are halves of it."""
    return [Face(s, area=1 / surfaces.count(s)) for s in surfaces]


class Part:
    """An import in a part. FeatureWorks finds a base in it and a hole with a fillet, and makes FEATURES of `made`; `defined` is the
    volume once relations have pulled at one of the sketches in `crooked`. Those in `tied` have relations from the beginning."""

    def __init__(self, kind="BaseBody", name="Imported1", base=1, details=2, made=100.0, defined=100.0, crooked=(), tied=()):
        self.features = [("Front", "RefPlane"), ("Origin", "OriginProfileFeature"), ("Notes", "CommentsFolder"), (name, kind)]
        self.base, self.details, self.made, self.defined, self.crooked, self.x = base, details, made, defined, crooked, dict.fromkeys(("Sketch1", "Sketch9"), 0.01)
        self.tied, self.relations, self.round = tied, set(), ()
        self.colour, self.material = (-1.0,) * 9, ""  # the colour is that of the import, which has none
        self.volume, self.path, self.stuck, self.picked, self.faces = 100.0, "", False, None, faces(*SURFACES, BORE)  # a STEP file has the bore in two halves
        self.solids = [self.body()]
        self.sheets, self.configurations, self.notes, self.under, self.scheme = [], ["Default"], [], [], None
        self.SketchManager = SimpleNamespace(ActiveSketch=None, InsertSketch=lambda build: setattr(self.SketchManager, "ActiveSketch", None))
        self.Extension = SimpleNamespace(DeleteSelection2=self.delete)

    @staticmethod
    def body():
        return SimpleNamespace(Visible=True, Check3=SimpleNamespace(Count=0), MaterialPropertyValues2=None, GetMaterialPropertyName=lambda config: ("", ""),
                               Copy=lambda: SimpleNamespace(GetFaces=lambda: [Face(s) for s in SURFACES]))

    def feature(self, name, kind):
        return SimpleNamespace(Name=name, GetTypeName2=lambda: kind, Select2=lambda *a: setattr(self, "picked", name), BreakLink=self.unlink, IsFrozen=lambda: False,
                               IsRolledBack=lambda: False, IsSuppressed2=lambda *a: (False,), GetFaces=lambda: self.faces[:2],
                               GetMaterialPropertyValues2=lambda *a: self.colour, GetFirstSubFeature=lambda: self.below(0),
                               GetSpecificFeature2=lambda: self.sketch(name))

    def below(self, i):
        """What the tree shows under the import."""
        return SimpleNamespace(Name=self.under[i], GetTypeName2=lambda: self.under[i].rstrip("1").replace(" ", ""), GetNextSubFeature=lambda: self.below(i + 1)) if i < len(self.under) else None

    def tree(self):
        return [self.Renamed(self, *f) for f in self.features]

    class Renamed:
        """A feature whose name can be set."""

        def __init__(self, part, name, kind):
            self.__dict__.update(part=part, name=name, inner=part.feature(name, kind))

        def __getattr__(self, what):
            return getattr(self.inner, what)

        def __setattr__(self, what, value):
            assert what == "Name"
            self.part.features = [(value, k) if n == self.name else (n, k) for n, k in self.part.features]
            self.__init__(self.part, value, self.GetTypeName2())

    def unlink(self, everything, silent):
        assert silent
        self.features[-1] = ("Imported1", "BaseBody")
        return 0

    def renew(self, features, volume, surfaces):
        self.features = [*self.features[:3], *features]
        self.volume, self.faces, self.solids, self.x = volume, faces(*surfaces), [self.body()], dict.fromkeys(self.x, 0.01)
        self.relations = set(self.tied)
        for n in self.notes:
            n.hangs = True

    def delete(self, options):
        if not self.stuck:
            self.features = [f for f in self.features if f[0] != self.picked]

    def CreateFeatureFromBody3(self, body, *_):
        assert body.GetFaces() and len(self.features) == 3
        self.renew([("Imported2", "BaseBody")], 100.0, [*SURFACES, BORE])
        return self.tree()[-1]

    def ForceRebuild3(self, top_only):
        """Only this solves the relations that are in a sketch from the beginning, and brings what they changed into the shape: after
        an ordinary rebuild SolidWorks shows the old one."""
        assert self.SketchManager.ActiveSketch is None
        for name in self.relations:
            self.solve(name)
        self.volume = self.made if all(x == 0.01 for x in self.x.values()) else self.defined

    def solve(self, name):
        """Relations pull a crooked sketch straight."""
        if name in self.crooked:
            self.x[name] = 0.010003

    def fully_define(self):
        self.relations.add(self.SketchManager.ActiveSketch)
        self.solve(self.SketchManager.ActiveSketch)

    def sketch(self, name=None):
        name = name or self.SketchManager.ActiveSketch
        point = lambda: SimpleNamespace(X=self.x[name], Y=0.0, SetCoords=lambda x, y, z: self.relations.isdisjoint([name]) and self.x.update({name: x}))
        return SimpleNamespace(name=name, Is3D=lambda: name in self.round, GetSketchPoints2=lambda: [point()], GetSketchSegments=lambda: None,
                               RelationManager=SimpleNamespace(DeleteAllRelations=lambda: self.relations.discard(name)))

    def ClearSelection2(self, everything):
        self.picked = None

    def GetConfigurationNames(self):
        return self.configurations

    def GetMaterialPropertyName2(self, config):
        return self.material, ""

    def GetPathName(self):
        return self.path

    @property
    def own(self):
        return self.features[3:]


class Works:
    """FeatureWorks: its first call answers 0 whatever the part is, it sees nothing in an import with a link, and once nothing of the
    body is left a further call fails inside."""

    def __init__(self, part):
        self.part, self.calls, self.found = part, [], []

    def RecognizeFeatureAutomatic(self, options):
        self.calls.append(options)
        if options == 5 in self.found:
            refuses(-2147417851)()
        if len(self.calls) == 1 or self.part.own[0][1] != "BaseBody":
            return 0
        n = {24: self.part.details, 5: self.part.base}[options]
        self.found += [options] if n else []
        return n

    def CreateFeatures(self, options):
        self.calls.append(("create", options))
        left = [] if 5 in self.found else [("Imported2", "BaseBody")]
        self.part.renew([*left, *(f for f in FEATURES if (5 if f in FEATURES[:3] else 24) in self.found)], self.part.made, SURFACES)
        return True


class Note:
    """An annotation on a face."""

    def __init__(self, name, face):
        self.name, self.on, self.hangs = name, face, False

    def GetName(self):
        return self.name

    def IsDangling(self):
        return self.hangs

    def GetAttachedEntities3(self):
        return [self.on]

    def SetAttachedEntities(self, faces):
        self.on, self.hangs = faces[0], False


@pytest.fixture
def works(monkeypatch, tmp_path):
    def install(part, code="swSuccess", users=()):
        sw, state = FakeSW(part), SimpleNamespace(loaded=[], given=[], edited=[])
        sw.part = lambda doc: doc
        sw.try_cast = lambda obj, iface: obj
        (tmp_path / "fworks").mkdir(exist_ok=True)
        (tmp_path / "fworks" / "fworks.dll").touch()

        def load(path):
            state.loaded.append("load")
            return getattr(sw.C, code)

        sw.app = SimpleNamespace(GetExecutablePath=lambda: str(tmp_path), LoadAddIn=load, UnloadAddIn=lambda path: state.loaded.append("unload"),
                                 GetUserPreferenceToggle=lambda k: True, SetUserPreferenceToggle=lambda k, v: state.loaded.append(v))

        def works():
            state.given.append(Works(part))
            return state.given[-1]

        def edit(name):
            state.edited.append(name)
            part.SketchManager.ActiveSketch = name

        for module in (fw, tc, tools_doc, tools_features, tools_inspect, fw.g, fw.pmi):
            monkeypatch.setattr(module, "SW", sw)
        for module, name, value in [
            (fw, "_object", works), (fw.g, "iter_features", lambda doc: doc.tree()), (fw.g, "faces", lambda doc: doc.faces),
            (fw.g, "bodies", lambda doc, hidden=False: doc.solids), (fw.g, "surface_bodies", lambda doc, hidden=False: doc.sheets), (fw.g, "face_info", lambda f, i: {"point": [v * 1000 for v in f.surface[1][0]]}),
            (fw.g, "feature_by_name", lambda doc, name: next((f for f in doc.tree() if f.Name == name), None)), (fw.pmi, "annotations", lambda doc: doc.notes),
            (fw.pmi, "label", lambda a: f"datum {a.name}"), (tools_features, "_surface_of", lambda f: f.surface), (tools_features, "_volume", lambda doc: doc.volume),
            (tools_features, "_dispatch_array", lambda faces: faces), (tools_features, "feature_error", lambda f: None),
            (tools_features, "_placement_sketch", lambda f: (SimpleNamespace(Name="Sketch9"), part.sketch("Sketch9"))),
            (tools_features, "_hole_data", lambda f: SimpleNamespace(ThruHoleDiameter=0.008, GetSketchPointCount=lambda: 2)),
            (tools_inspect, "_extent", lambda bodies: ([-0.04, 0.0, -0.025], [0.04, 0.012, 0.025])), (tc, "_dimensions", lambda f: [{"name": f"D1@{f.Name}@Part1.Part", "value": 12.0}]),
            (tools_sketch, "edit_sketch", edit), (tools_sketch, "_fully_define", lambda doc: doc.fully_define()),
            (tools_sketch, "active_sketch", lambda doc: doc.sketch()), (tools_sketch, "sketch_status", lambda s: "under_defined" if s.name == "Sketch9" else "fully_defined"),
            (tools_select, "_section_open", lambda doc: False), (tools_drawing, "_dimxpert_part", lambda doc, create: doc.scheme), (tools_doc, "_users", lambda path: list(users)),
        ]:
            monkeypatch.setattr(module, name, value)
        state.sw = sw
        return state

    return install


def test_the_whole_import_becomes_features(works):
    part = Part("MBimport", "p.step<1>")
    state = works(part)
    out = tc.convert_to_features()
    assert [r["feature"] for r in out["converted"]] == ["Plane1", "Boss-Extrude1", "Ø8 Hole1", "Fillet1"]  # not after a screw of about that size
    assert out["converted"][2] == {"feature": "Ø8 Hole1", "type": "HoleWzd", "count": 2, "dimensions": {"D1@Ø8 Hole1": 12.0}}
    assert out["before"] == {"volume_mm3": 100.0, "faces": 4, "size_mm": [80, 12, 50]} and out["after"] == {**out["before"], "faces": 3}
    assert "no longer follows its file (p.step<1>)" in out["note"] and "left_as_import" not in out
    assert [w.calls for w in state.given[1:]] == [[24, 24, 5, ("create", 2)]]  # the holes before the outline, and nothing after it
    assert state.loaded == ["load", False, True, "unload"]  # sketches that have to be fully defined are switched off for it
    assert state.edited == ["Sketch1", "Sketch9"] and out["not_fully_defined"] == ["Sketch9"] and "Not all of Sketch9 is defined: list_sketch" in out["note"]


def test_what_is_not_recognised_stays_and_an_add_in_of_the_user_stays_loaded(works):
    part = Part(base=0)
    state = works(part, code="swAddinAlreadyLoaded")
    out = tc.convert_to_features()
    assert out["left_as_import"] == {"feature": "Imported2", "faces": 2, "surfaces": {"plane": 2}} and [r["feature"] for r in out["converted"]] == ["Ø8 Hole1", "Fillet1"]
    assert "Imported2 is what FeatureWorks did not recognise" in out["note"] and "unload" not in state.loaded


def test_dimensions_that_move_the_shape_are_left_out(works):
    part = Part(defined=101.0, crooked=("Sketch1",))
    state = works(part)
    out = tc.convert_to_features()
    assert part.volume == 100 and out["not_fully_defined"] == ["Sketch1", "Sketch9"] and "finish_sketch" not in out["note"]  # which would move it
    assert "Sketch1 has no dimensions: relations would pull straight what is up to 0.003 mm off" in out["note"]
    assert part.x["Sketch1"] == 0.01 and part.relations == {"Sketch9"} and state.edited == ["Sketch1", "Sketch9"]  # as it was made, and the other one has its own
    part.ForceRebuild3(False)
    assert part.volume == 100


def test_no_sketch_gets_dimensions_when_it_is_not_known_which_one_moves_the_shape(works, monkeypatch):
    part = Part()
    state = works(part)  # and nothing in a sketch tells
    monkeypatch.setattr(Part, "ForceRebuild3", lambda self, top_only: setattr(self, "volume", 101.0 if self.relations else 100.0))
    out = tc.convert_to_features()
    assert "Sketch1, Sketch9 have no dimensions: with them the part would be another shape, as its volume would be 101 mm3 instead of 100." in out["note"]
    assert part.volume == 100 and not part.relations and state.edited == ["Sketch1", "Sketch9"] * 2


def test_a_sketch_that_got_other_points_has_no_distance_to_tell(works, monkeypatch):
    part = Part()
    works(part)
    monkeypatch.setattr(fw, "_moved", lambda was, now: math.inf)
    note = tc.convert_to_features()["note"]
    assert "Sketch1, Sketch9 have no dimensions: relations would change what is drawn, and the part would be another shape." in note and "inf" not in note


def test_an_error_while_a_sketch_gets_dimensions_is_told_as_one(works, monkeypatch):
    part = Part()
    works(part)
    monkeypatch.setattr(tools_sketch, "_fully_define", refuses(-2147352567))
    out = tc.convert_to_features()
    assert "Sketch1, Sketch9 have no dimensions: SolidWorks COM error 0x80020009" in out["note"] and "another shape" not in out["note"]
    assert part.SketchManager.ActiveSketch is None and not part.relations


def test_relations_of_featureworks_itself_do_not_move_the_shape_at_the_next_rebuild(works, monkeypatch):
    part = Part(defined=101.0, crooked=("Sketch1",), tied=("Sketch1",))
    works(part)
    assert "Sketch1 has no dimensions" in tc.convert_to_features()["note"] and part.relations == {"Sketch9"}
    part.ForceRebuild3(False)
    assert part.volume == 100
    part = Part(defined=101.0, crooked=("Sketch1",), tied=("Sketch1",))
    works(part)
    part_sketch = part.sketch
    part.sketch = lambda name=None: SimpleNamespace(**{**vars(part_sketch(name)), "RelationManager": SimpleNamespace(DeleteAllRelations=lambda: False)})  # they stay
    with pytest.raises(SwError, match="Nothing was converted, the part has its import back.*another shape after the next rebuild: its volume would be 101"):
        tc.convert_to_features()
    assert part.own == [("Imported1", "BaseBody")] and part.volume == 100


def test_the_position_of_a_hole_in_a_round_face_is_named_and_left_alone(works):
    part = Part()
    state = works(part)
    part.round = ("Sketch9",)
    out = tc.convert_to_features()
    assert out["not_fully_defined"] == ["Sketch9"] and state.edited == ["Sketch1"]


def test_an_error_while_the_import_is_measured_leaves_its_link(works, monkeypatch):
    part = Part("MBimport", "p.step<1>")
    works(part)
    monkeypatch.setattr(fw, "_annotated", refuses(-2147352567))
    with pytest.raises(pywintypes.com_error):
        tc.convert_to_features()
    assert part.own == [("p.step<1>", "MBimport")]


@pytest.mark.parametrize("change, says", [
    ({"made": 101.0}, "another shape: its volume would be 101 mm3 instead of 100"), ({"base": 0, "details": 0}, "it recognised no feature in this part"),
])
def test_another_shape_is_put_back_with_all_that_was_on_it(works, change, says):
    part = Part(**change)
    state = works(part)
    part.faces[1].MaterialPropertyValues = (1.0, 0.0, 0.0)
    part.notes = [Note("A", part.faces[0])]
    with pytest.raises(SwError, match=f"^Nothing was converted, the part has its import back.*{says}"):
        tc.convert_to_features()
    assert part.own == [("Imported1", "BaseBody")] and part.volume == 100 and state.loaded[-1] == "unload"
    assert part.faces[1].MaterialPropertyValues is not None and part.notes[0].on is part.faces[0] and not part.notes[0].hangs


def test_colours_and_annotations_go_to_the_new_faces(works):
    part = Part()
    works(part)
    for half in part.faces[2:]:
        half.MaterialPropertyValues = (0.0, 0.0, 1.0)
    part.notes = [Note("A", part.faces[0]), Note("B", Face(("other", [[1.0, 1.0, 1.0]], [], [])))]  # nothing is where B was
    out = tc.convert_to_features()
    assert [f.MaterialPropertyValues is not None for f in part.faces] == [False, False, True] and part.notes[0].on is part.faces[0]
    assert out["dangling"] == ["datum B"] and "delete it and make it again" in out["note"] and part.solids[0].MaterialPropertyValues2 is None
    part = Part()
    works(part)
    part.colour = (1.0,) * 9  # painted as a feature: the import is gone afterwards
    tc.convert_to_features()
    assert list(part.solids[0].MaterialPropertyValues2.value) == [1.0] * 9


def test_a_face_that_was_several_is_painted_only_when_all_of_them_were(works):
    """A patch of another colour on a flat face: the feature has one face there."""
    for colours in (((1.0, 0.0, 0.0), None), ((1.0, 0.0, 0.0), (0.0, 0.0, 1.0))):
        part = Part()
        works(part)
        for half, colour in zip(part.faces[2:], colours):
            half.MaterialPropertyValues = colour
        out = tc.convert_to_features()
        assert not any(f.MaterialPropertyValues for f in part.faces) and "was several in the import that were not all painted alike" in out["note"]
    part = Part(made=101.0)
    works(part)
    part.faces[2].MaterialPropertyValues = (1.0, 0.0, 0.0)
    with pytest.raises(SwError, match="has its import back") as told:  # with its two halves, one of which is painted
        tc.convert_to_features()
    assert "painted alike" not in str(told.value)


@pytest.mark.parametrize("made", [100.0, 101.0])
def test_a_material_of_the_body_itself_is_named_when_it_is_gone(works, monkeypatch, made):
    part = Part(made=made)
    works(part)
    part.solids[0].GetMaterialPropertyName = lambda config: ("Brass", "db") if config == "Default" else ("", "")
    if made == 100:
        assert "material of its own, Brass, which is gone" in tc.convert_to_features()["note"]
    else:
        with pytest.raises(SwError, match="has its import back.*material of its own, Brass, which is gone"):
            tc.convert_to_features()
        part = Part(made=made)
        works(part)
        part.solids[0].GetMaterialPropertyName = lambda config: ("Brass", "db") if config == "" else ("", "")
        monkeypatch.setattr(fw, "_put_on", refuses(-2147352567))  # and the colours do not go on either
        with pytest.raises(SwError, match="material of its own, Brass, which is gone.*could not all be put on it again"):
            tc.convert_to_features()
        return
    part = Part()
    works(part)
    part.material, part.solids[0].GetMaterialPropertyName = "Brass", lambda config: ("Brass", "db")
    assert "Brass" not in tc.convert_to_features().get("note", "")  # the part is of it as well, so nothing is another one


@pytest.mark.parametrize("where, says", [
    ("_defined", "^Nothing was converted, the part has its import back.*TypeError.*no longer follows its file"), ("_put_back", "could not be put back: .*TypeError.*Close the part without saving it"),
    ("_put_on", "^Nothing was converted, the part has its import back.*could not all be put on it again .*TypeError"),
])
def test_errors_of_every_kind_are_told_with_what_became_of_the_part(works, monkeypatch, where, says):
    """SolidWorks answers None where there should be a point or a definition."""
    part = Part("MBimport", "p.step<1>", made=100.0 if where == "_defined" else 101.0)
    works(part)
    monkeypatch.setattr(fw, where, lambda *a: list(None))
    with pytest.raises(SwError, match=says):
        tc.convert_to_features()


def test_what_stops_a_conversion_after_the_link_is_gone_says_so(works, monkeypatch):
    part = Part("MBimport", "p.step<1>")
    works(part)
    real, asked = fw._unfit, []
    monkeypatch.setattr(fw, "_unfit", lambda doc: asked.append(1) or (real(doc) if len(asked) == 1 else refuses(-2147352567)()))
    with pytest.raises(SwError, match="^Nothing was converted: .*0x80020009.*no longer follows its file"):
        tc.convert_to_features()
    monkeypatch.setattr(fw, "_unfit", real)
    part = Part("MBimport", "p.step<1>")
    works(part)
    part.unlink = lambda everything, silent: part.features.__setitem__(slice(3, None), [("Imported1", "BaseBody"), ("PlaneA", "RefPlane")]) or 0
    with pytest.raises(SwError, match="PlaneA came with the file and stands beside the import now. Delete that .*no longer follows its file"):
        tc.convert_to_features()


def test_an_error_after_the_conversion_takes_it_back(works, monkeypatch):
    part = Part()
    works(part)
    monkeypatch.setattr(tc, "_dimensions", refuses(-2147352567))
    with pytest.raises(SwError, match="Nothing was converted, the part has its import back.*0x80020009"):
        tc.convert_to_features()
    assert part.own == [("Imported1", "BaseBody")]


def test_a_part_that_has_its_import_back_is_not_to_be_undone(works, monkeypatch):
    """What is advised after a failure inside SolidWorks is for a part that it left half done."""
    part = Part()
    monkeypatch.setattr(registry, "SW", works(part).sw)  # it is still running
    monkeypatch.setattr(Works, "CreateFeatures", refuses(-2147417851))
    with pytest.raises(SwError, match="^Nothing was converted, the part has its import back.*0x80010105") as told:
        tc.convert_to_features()
    assert part.own == [("Imported1", "BaseBody")] and "undo what" not in str(told.value) and "partly done" not in str(told.value)


def test_an_import_that_is_back_without_its_colours_is_not_told_as_lost(works, monkeypatch):
    part = Part(made=101.0)
    works(part)
    monkeypatch.setattr(fw, "_put_on", refuses(-2147352567))
    with pytest.raises(SwError, match="^Nothing was converted, the part has its import back.*volume would be 101.*could not all be put on it again.*0x80020009") as told:
        tc.convert_to_features()
    assert part.own == [("Imported1", "BaseBody")] and part.volume == 100 and "without saving" not in str(told.value)


def test_a_circle_that_relations_changed_gets_its_radius_back(works):
    """Its centre, the only point it has, tells nothing of the radius."""
    state = works(Part())

    class Circle:
        radius = 0.005001

        def GetLength(self):
            return 2 * math.pi * self.radius

        def GetType(self):
            return state.sw.C.swSketchARC

        def IsCircle(self):
            return 1

        def SetRadius(self, r):
            self.radius = r

    circle = Circle()
    sketch = SimpleNamespace(RelationManager=SimpleNamespace(DeleteAllRelations=lambda: None), GetSketchPoints2=lambda: None, GetSketchSegments=lambda: [circle])
    fw._loosen(sketch, fw._Lines([], [2 * math.pi * 0.005]))
    assert circle.radius == pytest.approx(0.005, abs=1e-12)


def test_a_part_that_cannot_be_put_back_is_told_as_such(works, monkeypatch):
    part = Part(made=101.0)
    state = works(part)
    part.stuck = True
    with pytest.raises(SwError, match="could not be put back: Plane1, Sketch1, .* cannot be deleted. Close the part without saving it"):
        tc.convert_to_features()
    part = Part()
    state = works(part)
    monkeypatch.setattr(Works, "CreateFeatures", refuses(-2147023174))
    state.sw.session = lambda: None  # it is gone, and the part with it
    with pytest.raises(pywintypes.com_error):
        tc.convert_to_features()


def test_nothing_is_touched_without_featureworks(works, tmp_path):
    for code, says in (("swLicenseError", "no licence for FeatureWorks"), ("swRegistrationError", "could not load FeatureWorks")):
        part = Part("MBimport", "p.step<1>")
        state = works(part, code=code)
        with pytest.raises(SwError, match=says):
            tc.convert_to_features()
        assert part.own == [("p.step<1>", "MBimport")] and state.loaded == ["load"]
    (tmp_path / "fworks" / "fworks.dll").unlink()
    with pytest.raises(SwError, match="FeatureWorks is not installed"):
        tc.convert_to_features()


@pytest.mark.parametrize("change, says", [
    (lambda p: p.features.append(("Cut1", "ICE")), "beside the import it has Cut1"), (lambda p: p.features.pop(), "no import in it, it has its features already"),
    (lambda p: p.under.extend(["Solid Bodies Folder1", "Cosmetic Thread1"]), "FeatureWorks cannot take this part: Cosmetic Thread1 is on the import"),
    (lambda p: setattr(p, "scheme", SimpleNamespace(GetAnnotationCount=lambda: 9)), "has a DimXpert scheme.*action='clear'"),
    (lambda p: p.sheets.append(1), "holds 1 solid and 1 surface bodies"), (lambda p: (p.solids.clear(), p.sheets.append(1)), "no solid body; knit_surfaces"),
    (lambda p: setattr(p.solids[0], "Visible", False), "its body is hidden"), (lambda p: setattr(p.solids[0], "Check3", SimpleNamespace(Count=2)), "finds 2 faults"),
    (lambda p: p.configurations.append("Long"), "has 2 configurations"), (lambda p: setattr(p.SketchManager, "ActiveSketch", 1), "a sketch is open"),
])
def test_what_featureworks_would_answer_with_a_box_is_refused_before(works, change, says):
    part = Part()
    state = works(part)
    change(part)
    with pytest.raises(SwError, match=says):
        tc.convert_to_features()
    assert not state.loaded


def test_a_part_of_many_faces_takes_too_long_to_begin_unasked(works):
    part = Part()
    state = works(part)
    part.faces *= 95  # 380
    with pytest.raises(SwError, match="has 380 faces.*about 4 min.*max_faces=380"):
        tc.convert_to_features()
    assert not state.loaded and tc.convert_to_features(max_faces=380)["converted"]


def test_references_are_named_before_they_break(works):
    part = Part()
    part.path = "C:/x/ref.sldprt"
    state = works(part, users=["asm.sldasm"])
    with pytest.raises(SwError, match="asm.sldasm uses this part.*break_references=true"):
        tc.convert_to_features()
    assert not state.loaded and "Check the mates and dimensions in asm.sldasm" in tc.convert_to_features(break_references=True)["note"]


@pytest.mark.parametrize("args, says", [
    ({"faces": ["face@0,0,0"]}, "takes no faces"), ({"only_these": True}, "takes no faces"), ({"what": "holes"}, "needs `faces`"),
    ({"faces": ["face@0,0,0"], "what": "holes", "break_references": True}, "go with what='all'"), ({"faces": ["face@0,0,0"], "what": "holes", "max_faces": 400}, "go with what='all'"), ({"thread": "M6"}, "goes with what='holes'"),
])
def test_whole_part_and_single_faces_do_not_mix(args, says):
    with pytest.raises(SwError, match=says):
        tc.convert_to_features(**args)


@pytest.mark.parametrize("volume, box, faces, says", [
    (100.0, 80, [TOP, FLOOR, BORE], None), (100.0, 80, [*SURFACES, ("other", BORE[1], [], [])], None), (None, 80, SURFACES, "could not be read"), (100.02, 80, SURFACES, "its volume would be 100.02"), (100.0, 80.01, SURFACES, "outside size"),
    (100.0, 80, [TOP, FLOOR], r"its face at \[10.0, 0.0, 0.0\] would not be there"), (100.0, 80, [*SURFACES, ("sphere", [[0.0, 0.005, 0.0]], [], [0.005, 1.0])], r"a face at \[0.0, 5.0, 0.0\] that it does not have now"),
])
def test_one_shape_is_told_from_another(works, monkeypatch, volume, box, faces, says):
    part = Part()
    works(part)
    was, places = fw._shape(part), fw._places(part.faces)
    part.volume, part.faces = volume, [Face(s) for s in faces]
    monkeypatch.setattr(tools_inspect, "_extent", lambda bodies: ([-0.04, 0.0, -0.025], [box / 1000 - 0.04, 0.012, 0.025]))
    told = fw._other(part, was, places)
    assert told is None if says is None else re.search(says, told)


def test_a_face_is_looked_for_where_it_was(works):
    """In a large part a small hole is less than the volume may differ by, and a second one can be on the same axis: a hole through one arm
    of a fork that comes out through both, or the other way round. A free-form face can pass through one point of the old one only."""
    part = Part()
    works(part)
    arms, wave = [Face(BORE), Face(BORE, [0.01, 0.05, 0.0])], [[0.0, 0.001 * i, 0.0] for i in range(9)]
    skin, other = [("other", [p], [], []) for p in (wave[0], wave[4])]
    for was, now, says in [
        (arms, arms[:1], "face at [10.0, 50.0, 0.0] would not be there"), (arms[:1], arms, "a face at [10.0, 50.0, 0.0] that it does not have"),
        ([Face(skin, *wave)], [Face(other, *wave)], None), ([Face(skin, *wave)], [Face(other, *([0.0, y, 0.0001 * (i != 4)] for i, (_, y, _) in enumerate(wave)))], "would not be there"),
    ]:
        part.faces = [*(Face(s) for s in (TOP, FLOOR)), *now]
        told = fw._other(part, fw._shape(part), fw._places([*(Face(s) for s in (TOP, FLOOR)), *was]))
        assert told is None if says is None else says in told


def test_a_long_tree_is_not_dimensioned_to_the_end(works, monkeypatch):
    part = Part()
    state = works(part)
    clock = itertools.count(0, 40)
    monkeypatch.setattr(fw.time, "monotonic", lambda: next(clock))
    out = tc.convert_to_features()
    assert out["not_fully_defined"] == ["Sketch9"] and state.edited == ["Sketch1"] and "no time to give Sketch9 dimensions" in out["note"]
    assert "volume_mm3 is not that of `after`" in out["note"] and "gives a point another place" in out["note"]  # nobody has seen whether relations would change it
