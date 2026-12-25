"""Mending an import: what is tried in which order, what counts as better, and that nothing is left worse than it was. SolidWorks'
import diagnosis is a stand-in that does what the real one was seen to do; missing faces are worked out in test_missing.py."""

import contextlib
from dataclasses import replace
from types import SimpleNamespace as NS

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest
import test_missing as shapes

from solidworks_mcp import heal, relink, tools_doc, tools_features, tools_inspect
from solidworks_mcp.errors import SwError

LID = shapes.outline(*shapes.TOP)
SOUND = dict(solids=1, sheets=0, volume=24000.0, faces=6)


class Body:
    def __init__(self, name, by="part.step<1>", visible=True):
        self.Name, self.by, self.Visible, self.MaterialPropertyValues2, self.box = name, by, visible, None, None
        self.face = NS(GetArea=lambda: 5200e-6, GetFeature=lambda: None if self.by is None else NS(Name=self.by), GetBody=lambda: self, MaterialPropertyValues=None)

    def GetFaces(self):
        return [self.face]

    def GetFaceCount(self):
        return 5

    def GetType(self):
        return int(self.Name.startswith("sheet"))

    def Copy2(self, ids):
        return Body(f"{self.Name}-copy", self.by)

    def HideBody(self, hide):
        self.Visible = not hide


def extent(bodies):
    """The extent (m) of those bodies that a test gives one."""
    boxes = [b.box for b, _ in bodies if b.box]
    return ([min(c) for c in zip(*(low for low, _ in boxes))], [max(c) for c in zip(*(high for _, high in boxes))]) if boxes else None


class Seen(heal.State):
    """A state that no SolidWorks was asked for."""

    def __init__(self, solids=0, sheets=1, faults=0, rims=(), loose=(), volume=0.0, faces=5, size=(40.0, 30.0, 20.0)):
        self.solids, self.sheets = [Body(f"solid{k}") for k in range(solids)], [Body(f"sheet{k}") for k in range(sheets)]
        self.bodies, self.brought, self.files = self.solids + self.sheets, self.sheets, {"part.step<1>"}
        self.faulty = {b.Name: (0, [], []) for b in self.bodies}
        if faults:
            self.faulty[self.bodies[0].Name] = (faults, [21] * faults, [{"problem": "the face runs into itself", "at": "face@1,2,3"}] * faults)
        self.rims = [r if r.body.startswith("sheet") and r.body != "sheet" else replace(r, body="sheet0") for r in rims]
        self.gaps = [(r.body, r.edges) for r in self.rims]
        self.loose, self.unread = [{"gap_mm": g, "at": "edge@0,0,0"} for g in loose], 0
        self.volume, self.faces, self.size = volume, faces, list(size)


class Part:
    """A part whose import the diagnosis takes from one state to the next. A step it takes back by making the bodies again from copies."""

    def __init__(self, monkeypatch, *states, own=()):
        self.states, self.at, self.calls, self.made, self.undone, self.again = list(states), 0, [], 0, 0, []
        self.link = NS(Name="part.step<1>", Is3DInterconnectFeature=True, GetTypeName2=lambda: "MBimport", BreakLink=self.unlink)
        monkeypatch.setattr(heal.SW, "_C", NS(swSheetBody=1))
        monkeypatch.setattr(heal.SW, "cast", lambda obj, iface: obj, raising=False)
        monkeypatch.setattr(heal.SW, "cast_all", lambda objs, iface: list(objs), raising=False)
        monkeypatch.setattr(heal.SW, "part", lambda doc: doc, raising=False)
        monkeypatch.setattr(heal, "State", lambda doc, tolerances=True: self.states[self.at])
        monkeypatch.setattr(heal, "imports", lambda doc: [self.link])
        monkeypatch.setattr(heal, "_own", lambda doc: list(own))
        monkeypatch.setattr(tools_features, "_discard", self.discard)
        monkeypatch.setattr(tools_inspect, "_extent", extent)
        self.notes = [{}]
        monkeypatch.setattr(relink, "_annotated", lambda doc: self.notes[min(self.made, len(self.notes) - 1)])

    def unlink(self, everywhere, silent):
        assert silent is True  # or SolidWorks asks
        self.link.Is3DInterconnectFeature = False

    def ImportDiagnosis(self, close, remove, fix, options):
        self.calls.append(close)
        self.at = min(self.at + 1, len(self.states) - 1)
        return 0  # whatever came of it

    def CreateFeatureFromBody3(self, body, surface, options):
        assert surface == (body.GetType() == 1)
        self.made += 1
        self.again.append(body)
        return body

    def discard(self, doc, feature):
        assert self.made == len(self.states[self.at - 1].bodies), "the bodies are not all there again"
        self.at, self.undone = self.at - 1, self.undone + 1

    def ClearSelection2(self, everything):
        pass


def test_a_side_that_is_missing_is_closed_by_the_diagnosis(monkeypatch):
    part = Part(monkeypatch, Seen(rims=[LID]), Seen(**SOUND))
    out = heal.repair(part)
    assert out["repaired"] and part.calls == [True] and part.undone == 0 and "left" not in out
    assert out["closed"] == [{"with": "a flat face", "sure": True, "center": [20, 15, 20], "size_mm": [40, 30, 0]}]
    assert (out["before"]["openings"], out["after"]["openings"], out["after"]["volume_mm3"]) == (1, 0, 24000)
    assert "part.step<1> to its file is gone" in out["note"]


def test_a_lid_is_not_sure_when_other_openings_are_not_known(monkeypatch):
    """One of them may be the rim of a hole in it, which the diagnosis closes by itself."""
    old = Seen(rims=[LID])
    old.gaps = [*old.gaps, ("sheet0", ["an edge of a broken face"])]
    out = heal.repair(Part(monkeypatch, old, Seen(**SOUND)))
    assert [x["sure"] for x in out["closed"]] == [False]


def test_the_diagnosis_is_asked_again_while_it_helps(monkeypatch):
    apart = [shapes.outline(*shapes.TOP, body=f"sheet{k}") for k in range(5)]  # sheets edge to edge: they are sewn first
    part = Part(monkeypatch, Seen(sheets=5, rims=apart), Seen(rims=[LID]), Seen(**SOUND))
    assert heal.repair(part)["repaired"] and part.calls == [True, True]


@pytest.mark.parametrize("worse, says", [
    (Seen(solids=1, sheets=0, volume=24000.0, faults=4), "left 4 faults where there were 0"),
    (Seen(solids=1, sheets=0, volume=24000.0, size=(40, 30, 25)), "outside size went from"),
    (Seen(solids=1, sheets=1, volume=600.0, rims=[LID, LID]), "opened the skin further"),
])
def test_what_makes_it_worse_is_undone(monkeypatch, worse, says):
    part = Part(monkeypatch, Seen(rims=[LID]), worse)
    out = heal.repair(part)
    assert not out["repaired"] and part.undone == 1 and out["before"] == out["after"] and says in out["note"] and "as they were" in out["note"]
    assert out["left"] == ["body:sheet0 is open in 1 places; check_geometry lists the edges round them, for fill_surface or surface(kind='untrim')."]


def test_what_is_put_back_has_its_names_and_colours_and_stays_hidden(monkeypatch):
    """The bodies are made again from copies, which have none of that; and a datum on a face of the old ones hangs."""
    monkeypatch.setattr(heal.missing, "doubles", tuple)
    old = Seen(solids=1, sheets=1, volume=24000.0, faults=1, rims=[LID])
    old.solids[0].Name, old.solids[0].Visible, old.solids[0].face.MaterialPropertyValues = "Housing", False, (1.0, 0.0, 0.0)
    old.faulty = {"Housing": old.faulty["solid0"], "sheet0": (0, [], [])}
    part = Part(monkeypatch, old, Seen(solids=1, sheets=1, volume=12000.0))
    part.notes = [{"DetailItem1": relink._Note("Datum A", False, None), "DetailItem2": relink._Note("Datum B", True, None)}, {"DetailItem1": relink._Note("Datum A", True, None)}]
    out = heal.repair(part)
    assert [(b.Name, b.Visible, b.face.MaterialPropertyValues) for b in part.again] == [("Housing", False, (1.0, 0.0, 0.0)), ("sheet0", True, None)] and "lost their face: Datum A. Delete" in out["note"]


def test_a_diagnosis_that_did_nothing_is_not_undone(monkeypatch):
    """There would be no step of it to take back, only the user's own last one."""
    loose = Seen(solids=1, sheets=0, volume=24120.0, loose=[0.3])
    part = Part(monkeypatch, loose, loose)
    out = heal.repair(part)
    assert part.undone == 0 and not out["repaired"] and "changed nothing" in out["note"] and "gaps of up to 0.3 mm (at edge@0,0,0)" in out["left"][0]


def test_loose_edges_may_change_the_volume_by_as_much_as_they_are_loose(monkeypatch):
    loose = Seen(solids=1, sheets=0, volume=24004.0, loose=[0.06])
    assert heal.repair(Part(monkeypatch, loose, Seen(**SOUND)))["after"]["volume_mm3"] == 24000
    out = heal.repair(Part(monkeypatch, loose, Seen(**SOUND | {"volume": 22000.0})))  # 5200 mm2 of skin times 0.07 mm are 364 mm3
    assert not out["repaired"] and "volume went from 24004 to 22000 mm3" in out["note"]


@pytest.mark.parametrize("volume, solids, kept", [(12000.0, 1, False), (24010.0, 1, True), (30000.0, 2, True), (20000.0, 2, False)])
def test_a_solid_beside_a_sheet_keeps_its_volume(monkeypatch, volume, solids, kept):
    """Whatever the sheet turns into: closed, it is a solid of its own and adds to the volume."""
    faulty = Seen(solids=1, sheets=1, volume=24000.0, faults=1, rims=[LID])
    part = Part(monkeypatch, faulty, Seen(solids=solids, sheets=0, volume=volume))
    out = heal.repair(part)
    assert out["repaired"] is kept and part.undone == (not kept) and (kept or "volume went from 24000 to" in out["note"])


def test_a_result_that_cannot_be_read_is_put_back(monkeypatch):
    part = Part(monkeypatch, Seen(rims=[LID]), Seen(solids=1, sheets=0))
    monkeypatch.setattr(heal, "State", lambda doc, tolerances=True: 1 / 0 if part.at else part.states[0])
    monkeypatch.setattr(heal.SW, "session", lambda: part, raising=False)
    out = heal.repair(part)
    assert not out["repaired"] and part.undone == 1 and "do not answer" in out["note"]


def test_a_diagnosis_that_ends_in_an_error_leads_to_the_next_way(monkeypatch):
    """What it had done by then is taken back like any other."""
    part, given = Part(monkeypatch, Seen(faults=1, rims=bore()), Seen(faults=4)), []
    diagnosis = part.ImportDiagnosis

    def throws(*options):
        diagnosis(*options)
        raise OSError("The server threw an exception.")

    monkeypatch.setattr(part, "ImportDiagnosis", throws, raising=False)
    monkeypatch.setattr(heal.SW, "session", lambda: part, raising=False)
    monkeypatch.setattr(heal, "_rebuild", lambda doc, old: (given.append((part.undone, old.faults)), (Seen(**SOUND), []))[1])
    assert heal.repair(part)["repaired"] and part.calls == [False] and given == [(1, 1)]


def test_nothing_is_diagnosed_that_could_not_be_put_back(monkeypatch):
    part = Part(monkeypatch, Seen(rims=[LID]), Seen(**SOUND))
    monkeypatch.setattr(Body, "Copy2", lambda self, internal: None)
    out = heal.repair(part)
    assert not out["repaired"] and part.calls == [] and part.link.Is3DInterconnectFeature and "made no copy of a body" in out["note"]


def test_a_sound_import_is_not_touched(monkeypatch):
    part = Part(monkeypatch, Seen(**SOUND))
    out = heal.repair(part)
    assert not out["repaired"] and "Nothing is wrong" in out["note"] and part.link.Is3DInterconnectFeature and part.calls == []
    monkeypatch.setattr(heal, "imports", lambda doc: [])
    with pytest.raises(SwError, match="this part has none"):
        heal.repair(part)


def test_a_surface_of_ones_own_is_no_fault_of_the_import(monkeypatch):
    monkeypatch.setattr(heal.SW, "cast", lambda obj, iface: obj, raising=False)
    monkeypatch.setattr(heal.SW, "cast_all", lambda objs, iface: list(objs), raising=False)
    state = Seen(solids=1, sheets=0)
    state.sheets = [Body("sheet0"), Body("sheet1", "Surface-Extrude1"), Body("sheet2", None)]
    assert [b.Name for b in state._brought()] == ["sheet0"]
    state.sheets = state.sheets[1:]
    assert state._brought() == []
    state.solids = []  # knitted from what came in, for nothing else can be the import
    assert state._brought() == state.sheets
    state.files = set()
    assert state._brought() == []


def test_an_import_of_open_surfaces_is_not_ok_whatever_stands_beside_it(monkeypatch):
    """A boss of one's own on it is a solid too. With a solid of the file beside them the hint tells of the surfaces."""
    state = Seen(solids=1, sheets=1, rims=[LID] * 25)
    monkeypatch.setattr(heal.SW, "cast", lambda obj, iface: obj, raising=False)
    monkeypatch.setattr(heal.SW, "cast_all", lambda objs, iface: list(objs), raising=False)
    monkeypatch.setattr(heal, "State", lambda doc, tolerances: state)
    monkeypatch.setattr(heal, "imports", lambda doc: [NS(Name="part.step<1>")])
    described = []
    monkeypatch.setattr(heal.missing, "rim", lambda body, edges, near: (described.append(edges), LID)[1])
    solids, (sheet,), ok, more = heal.report(None)
    assert ok and "not closed into a solid" in more["hint"] and [b["body"] for b in solids] == ["solid0"]
    assert (len(sheet["openings"]), sheet["opening_count"], len(described)) == (20, 25, 20)  # no more are asked for than are told
    state.solids[0].by = "Boss-Extrude1"
    assert heal.report(None)[2] is False


def bore():
    return [shapes.rim(shapes.arc((20, 15, z), 5), beside=shapes.flat(z)) for z in (20, 0)]


def test_a_bore_is_made_again_before_the_diagnosis_can_put_lids_on_it(monkeypatch):
    hole, order = Seen(rims=bore()), []
    part = Part(monkeypatch, hole, Seen(**SOUND))
    new = Seen(solids=1, sheets=0, volume=22429.2, faces=7)
    monkeypatch.setattr(heal, "_rebuild", lambda doc, old: (order.append("made"), (new, [{"with": "a cylinder", "sure": True}]))[1])
    out = heal.repair(part)
    assert order == ["made"] and part.calls == [] and out["after"]["volume_mm3"] == 22429.2 and out["closed"][0]["with"] == "a cylinder" and "note" not in out

    def refuse(doc, old):
        raise heal._Failed("SolidWorks could not make a missing face")

    monkeypatch.setattr(heal, "_rebuild", refuse)
    out = heal.repair(part)
    assert part.calls == [True] and [x["sure"] for x in out["closed"]] == [False, False] and "had another shape" in out["note"]


def test_two_sides_that_the_diagnosis_closes_are_not_sure(monkeypatch):
    """It closes a rim with one face, whatever two the edges give away: 21555.556 mm3 instead of 24000."""
    def refuse(doc, old):
        raise heal._Failed("SolidWorks could not make a missing face")

    sides = shapes.outline((0, 0, 20), (40, 0, 20), (40, 0, 0), (40, 30, 0), (40, 30, 20), (0, 30, 20))
    part = Part(monkeypatch, Seen(rims=[sides]), Seen(**SOUND | {"volume": 21555.556}))
    monkeypatch.setattr(heal, "_rebuild", refuse)
    assert [(x["with"], x["sure"]) for x in heal.repair(part)["closed"]] == [("a surface that SolidWorks guessed", False)]


def test_each_way_is_given_the_part_as_it_is_by_then(monkeypatch):
    """What was tried in vain and put back has made new bodies of the old ones, whose faces and edges answer nothing any more."""
    part, given = Part(monkeypatch, Seen(faults=1), Seen(faults=4)), []

    def now(doc, tolerances=True):
        state = Seen(**SOUND) if part.calls[-1:] == [True] else part.states[1] if part.at else Seen(faults=1, rims=bore())
        state.born = part.made
        return state

    def rebuild(doc, old):
        given.append(("made", old.born, part.made))
        raise heal._Failed("SolidWorks could not make a missing face")

    diagnose = heal._diagnose
    monkeypatch.setattr(heal, "State", now)
    monkeypatch.setattr(heal, "_rebuild", rebuild)
    monkeypatch.setattr(heal, "_diagnose", lambda doc, old, close: (given.append((close, old.born, part.made)), diagnose(doc, old, close))[1])
    out = heal.repair(part)
    assert given == [(False, 0, 0), ("made", 1, 1), (True, 1, 1)] and part.undone == 1 and out["repaired"] and out["after"]["volume_mm3"] == 24000


@pytest.mark.parametrize("alive", [True, False])
def test_an_error_in_making_a_missing_face_leads_to_the_next_way(monkeypatch, alive):
    """Unless it is SolidWorks that is gone."""
    def fails(face):
        raise OSError("The object invoked has disconnected from its clients.")

    part = Part(monkeypatch, Seen(rims=bore()), Seen(**SOUND))
    monkeypatch.setattr(heal.missing, "sheet", fails)
    monkeypatch.setattr(heal.SW, "session", lambda: part if alive else None, raising=False)
    with contextlib.nullcontext() if alive else pytest.raises(OSError, match="disconnected"):
        assert heal.repair(part)["repaired"]
    assert part.calls == [True] * alive


def test_a_broken_face_beside_a_bore_leaves_it_to_the_diagnosis(monkeypatch):
    """How the face there would go on past the circle is asked when the circles are paired, and it has no surface to tell."""
    part = Part(monkeypatch, Seen(rims=[replace(r, past=lambda: None.EvaluateAtPoint(0, 0, 0)) for r in bore()]), Seen(**SOUND))
    out = heal.repair(part)
    assert out["repaired"] and part.calls == [True] and [x["sure"] for x in out["closed"]] == [False, False]


@pytest.mark.parametrize("sure", [True, False])
def test_a_piece_of_a_ball_reaches_further_out_than_its_edges(monkeypatch, sure):
    """A ball of diameter 20 on a neck of 8, without the half that looks along y: 14 mm wide. A guess may not make it larger."""
    @contextlib.contextmanager
    def nothing_left(doc):
        try:
            yield
        except SwError:
            part.at = part.made = 0
            raise

    ball = shapes.Surface("sphere", [0.0, 0.0, 0.0], shapes.Z, 0.010)
    rim = shapes.ball_rim(180, neck=4, beside=[ball, ball, shapes.wall(0, 0, 4)] if sure else None)
    part = Part(monkeypatch, Seen(rims=[rim], size=(20.0, 14.0, 40.0)), Seen(**SOUND | {"size": (20.0, 20.0, 40.0)}))
    part.states[0].bodies[0].box, half = (shapes.m([-10, -10, -30]), shapes.m([10, 4, 10])), Body("sheet1")
    half.box = (shapes.m([-10, 0, -9.165]), shapes.m([10, 10, 10]))
    monkeypatch.setattr(tools_features, "_or_nothing", nothing_left)
    monkeypatch.setattr(tools_features, "_knit", lambda doc, bodies, solid, near: (setattr(part, "at", 1), {"solid": True})[1])
    monkeypatch.setattr(heal.g, "surface_bodies", lambda doc: [])
    monkeypatch.setattr(heal.missing, "sheet", lambda face: half)
    out = heal.repair(part)
    assert out["repaired"] is sure and part.calls == [True] * (not sure)
    if sure:
        assert [(x["with"], x["sure"]) for x in out["closed"]] == [("a ball-shaped face of radius 10 mm", True)] and "note" not in out
    else:
        assert "outside size went from [20.0, 14.0, 40.0] to [20.0, 20.0, 40.0] mm" in out["note"]


def test_faulty_faces_are_mended_before_missing_ones_are_knitted_in(monkeypatch):
    part = Part(monkeypatch, Seen(faults=1, rims=bore()), Seen(rims=bore()))
    monkeypatch.setattr(heal, "_rebuild", lambda doc, old: (Seen(**SOUND), []))
    assert heal.repair(part)["after"]["faults"] == 0 and part.calls == [False]


def test_nothing_more_is_tried_on_a_part_that_could_not_be_put_back(monkeypatch):
    @contextlib.contextmanager
    def leaves_something(doc):
        try:
            yield
        except SwError as e:
            raise tools_features.LeftBehind(e, "Surface-Imported2") from e

    def refuse(doc, bodies, solid, near):
        raise SwError("The surfaces were not joined")

    part = Part(monkeypatch, Seen(rims=bore()), Seen(**SOUND))
    monkeypatch.setattr(tools_features, "_or_nothing", leaves_something)
    monkeypatch.setattr(heal.g, "surface_bodies", lambda doc: [])
    monkeypatch.setattr(heal.missing, "sheet", lambda face: Body("sheet1"))
    monkeypatch.setattr(tools_features, "_knit", refuse)
    with pytest.raises(tools_features.LeftBehind, match="Surface-Imported2 is still in the tree"):
        heal.repair(part)
    assert part.calls == []


def test_each_skin_is_knitted_with_its_own_faces(monkeypatch):
    """SolidWorks makes one body of what it is given to knit, or none: two solids of a file are not closed in one go."""
    rims = [replace(r, body=f"sheet{k}") for k in (0, 1) for r in bore()] + [replace(LID, body="sheet1")]
    rims[2:4] = [replace(r, runs=[[[x + 0.1, y, z] for x, y, z in run] for run in r.runs], arcs=[r.arcs[0]._replace(point=[0.12, *r.arcs[0].point[1:]])]) for r in rims[2:4]]
    part, there, knitted = Part(monkeypatch, Seen(sheets=2, rims=rims), Seen(solids=2, sheets=0)), [Body("sheet0"), Body("sheet1")], []
    monkeypatch.setattr(tools_features, "_or_nothing", lambda doc: contextlib.nullcontext())
    monkeypatch.setattr(tools_features, "_knit", lambda doc, bodies, solid, near: (knitted.append(bodies), setattr(part, "at", 1), {"solid": True})[2])
    monkeypatch.setattr(heal.g, "surface_bodies", lambda doc: list(there))
    monkeypatch.setattr(heal.missing, "sheet", lambda face: Body("a temporary one"))
    monkeypatch.setattr(part, "CreateFeatureFromBody3", lambda body, surface, options: there.append(Body(f"sheet{len(there)}")), raising=False)
    out = heal.repair(part)
    assert out["repaired"] and sorted(knitted) == [["sheet0", "sheet2"], ["sheet1", "sheet3", "sheet4"]] and part.calls == []


@pytest.mark.parametrize("some", [False, True])
@pytest.mark.parametrize("apart, near, tries", [(0.001, 0.0025, [0.0025]), (0.02, 0.0025, [0.0025, 0.1]), (0.02, 0.6, [0.1]), (0.3, 0.0025, [0.0025, 0.1])])
def test_a_skin_whose_edges_are_further_apart_is_knitted_with_the_widest_gap(monkeypatch, apart, near, tries, some):
    """`some`: others of its edges meet, so that the surfaces are joined along those and left open. That is kept only when nothing closes it."""
    tried, undone = [], []

    @contextlib.contextmanager
    def nothing_left(doc):
        try:
            yield
        except SwError:
            undone.append(tried[-1])
            raise

    def knit(doc, bodies, solid, tolerance):
        tried.append(tolerance)
        if tolerance < apart and not some:
            raise SwError("The surfaces were not joined")
        return {"solid": tolerance >= apart}

    monkeypatch.setattr(tools_features, "_or_nothing", nothing_left)
    monkeypatch.setattr(tools_features, "_knit", knit)
    with pytest.raises(SwError, match="not joined") if apart > 0.1 and not some else contextlib.nullcontext():
        heal._close(None, ["sheet0", "sheet1"], near)
    assert tried == tries and undone == [t for t in tries if t < apart and not (some and t == 0.1)]


def test_an_opening_beside_a_broken_face_is_counted_and_no_more(monkeypatch):
    """What SolidWorks answers about such a face can be anything, and the check is there for just these parts."""
    monkeypatch.setattr(heal.missing, "rim", lambda body, edges, near: LID if edges == ["good"] else 1 / 0)
    state = heal.State.__new__(heal.State)
    state.gaps, state.sheets = [("sheet", ["good"]), ("sheet", ["broken"])], [Body("sheet")]
    assert state.rims == [LID] and state.unsewn is False


def test_a_large_body_is_not_asked_for_all_its_edges(monkeypatch):
    """Each edge takes some milliseconds: a body with a hundred thousand of them would hold SolidWorks for minutes."""
    monkeypatch.setattr(heal.SW, "cast_all", lambda objs, iface: list(objs), raising=False)
    monkeypatch.setattr(heal, "place", lambda e: "edge@0,0,0")
    asked = []
    edges = lambda n: tuple(NS(IsTolerant=lambda k=k: (asked.append(k), (k % 1000 == 0, 2e-5))[1]) for k in range(n))  # noqa: E731
    state = Seen(solids=1, sheets=0)
    state.bodies = [NS(GetEdges=lambda n=n: edges(n), GetEdgeCount=lambda n=n: n) for n in (100, 9000, 50)]
    assert state._loose() == ([{"gap_mm": 0.02, "at": "edge@0,0,0"}] * 4, 9150 - 2500) and len(asked) == 2500


def test_features_of_ones_own_keep_the_diagnosis_away(monkeypatch):
    part = Part(monkeypatch, Seen(solids=1, sheets=0, volume=24000.0, loose=[0.06]), own=["Cut-Extrude1"])
    out = heal.repair(part)
    assert part.calls == [] and part.link.Is3DInterconnectFeature and not out["repaired"] and "Cut-Extrude1 already do" in out["note"]


def test_faults_are_told_in_words_with_their_place(monkeypatch):
    names = {21: ["swFaceSelfIntersecting"], 3: ["swSomethingElse"]}
    face = NS(kind="IFace2")
    monkeypatch.setattr(heal.SW, "cast", lambda obj, iface: obj, raising=False)
    monkeypatch.setattr(heal.SW, "try_cast", lambda obj, iface: obj if getattr(obj, "kind", None) == iface else None, raising=False)
    monkeypatch.setattr(heal, "const_names", lambda prefix, code: names[code])
    monkeypatch.setattr(heal.g, "face_info", lambda f, i: {"point": [12.3456, 1234.5678, -0.5]})
    found = NS(Count=2, ErrorCode=lambda i: (21, 3)[i], Entity2=lambda i: (face, None)[i])
    assert heal.faults(NS(Check3=found)) == (2, [21, 3], [{"problem": "the face runs into itself", "at": "face@12.3456,1234.5678,-0.5"}, {"problem": "unknown fault 3"}])
    assert heal.faults(NS(Check3=None)) == (0, [], [])
    assert heal.place(NS(kind="IEdge")) is None  # so broken that it does not answer


@pytest.mark.parametrize("kind, radius, size, says", [
    ("sphere", 0.004000033737, 0.0, "a ball-shaped face of radius 4 mm"), ("cylinder", 0.00400001, 0.0, "a cylinder of diameter 8 mm"),
    ("cylinder", 0.00317, 0.0, "a cylinder of diameter 6.34 mm"), ("torus", 0.012, 0.001999966, "a rounding of radius 2 mm"), ("sphere", 1.23456, 0.0, "a ball-shaped face of radius 1234.56 mm")])
def test_the_size_of_a_face_that_was_told_from_free_form_edges(kind, radius, size, says):
    """The circle of an edge that comes as a free-form curve is worked out from points of it, some 0.00003 mm off."""
    assert heal._words(shapes.missing.Face(shapes.Surface(kind, [0.0] * 3, shapes.Z, radius, size), [], [], True)) == says


def test_what_stands_on_an_import(monkeypatch):
    feature = lambda name, kind: NS(Name=name, GetTypeName2=lambda: kind)
    tree = [feature("Lights", "DirectionLight"), feature("Top Plane", "RefPlane"), feature("part.step<1>", "MBimport"), feature("Notes", "InkMarkupFolder")]
    monkeypatch.setattr(heal.g, "iter_features", lambda doc: tree)
    assert heal._own(None) == [] and [f.Name for f in heal.imports(None)] == ["part.step<1>"]
    tree.append(feature("Sketch1", "ProfileFeature"))
    assert heal._own(None) == ["Sketch1"]


@pytest.mark.parametrize("given, says", [
    ({}, "Give the path"), ({"repair": True, "save_as": "x"}, "save_as needs the path"), ({"repair": True, "path": "m.stl"}, "only triangles"),
    ({"repair": True, "path": "m.step", "replace": "m.step<1>"}, "replace first"),
])
def test_what_repair_does_not_go_with(tmp_path, monkeypatch, given, says):
    from solidworks_mcp import registry
    from solidworks_mcp.config import Settings

    registry.configure(Settings(workspace=tmp_path, audit_enabled=False))
    for n in ("m.stl", "m.step"):
        (tmp_path / n).write_text("")
    with pytest.raises(SwError, match=says):
        tools_doc.import_file(**given)


class Pressed:
    """The part of an indent: a sheet and a block through it. SolidWorks closes the sheet round the side of the block it takes the face to be on."""

    def __init__(self, monkeypatch, near=0.001, faults=0, kinds=(0, 0), volume=19016.0, fails=False, error=None, name="Indent1"):
        body = lambda name, kind, mm3: NS(Name=name, GetType=lambda: kind, GetMassProperties=lambda density: [0, 0, 0, mm3 * 1e-9], Check3=NS(Count=faults, ErrorCode=lambda i: 21, Entity2=lambda i: None),
                                          GetFaces=lambda: [NS(GetClosestPointOn=lambda x, y, z: [x, -0.010 - near, z])])
        self.sheet, self.block, self.formed = body("Tray", kinds[0], 16000.0), body("Block", kinds[1], 9000.0), body(name, 0, volume)
        self.bodies, self.args = [self.sheet, self.block], None
        self.FeatureManager, self.fails, self.error = self, fails, error
        for n, f in {"cast": lambda obj, iface: obj, "cast_all": lambda objs, iface: list(objs), "try_cast": lambda obj, iface: None, "active": lambda kind=None: self}.items():
            monkeypatch.setattr(heal.SW, n, f, raising=False)
        monkeypatch.setattr(heal.SW, "_C", NS(swSolidBody=0))
        monkeypatch.setattr(heal, "const_names", lambda prefix, code: ["swFaceSelfIntersecting"])
        g = tools_features.g
        monkeypatch.setattr(g, "resolve", lambda doc, ref: NS(kind=ref.split("@")[0].split(":")[0], obj=self.sheet if "Tray" in ref else NS(GetBody=lambda: self.sheet if "@0,2," in ref else self.block, GetClosestPointOn=lambda x, y, z: [x, -0.010, z]),
                                                              select=lambda doc, append=True, mark=0: None))
        monkeypatch.setattr(g, "Ref", lambda obj, kind, label: NS(select=lambda doc, append=True, mark=0: None))
        monkeypatch.setattr(g, "bodies", lambda doc, hidden=False: self.bodies)
        monkeypatch.setattr(tools_features, "_or_nothing", contextlib.nullcontext)
        monkeypatch.setattr(tools_features, "result", self.result)

    def ClearSelection2(self, everything):
        pass

    def InsertIndent(self, *args):
        self.args = args
        if not self.fails and not self.error:
            self.bodies = [self.block, self.formed]
        return None if self.fails else NS(Name="Indent1")

    def result(self, doc, feature, what, hint=""):
        if feature is None:
            raise SwError(hint)
        return {"feature": feature.Name} | ({"rebuild": self.error} if self.error else {})

    def ClosestDistance(self, a, b):
        return 0.001, (0, 0, 0), (0, 0, 0)


def test_an_indent_tells_what_it_formed(monkeypatch):
    part = Pressed(monkeypatch)
    out = tools_features.indent(target="Tray", tool_face="face@0,-10,0", clearance=1, thickness=2)
    assert part.args == (pytest.approx(0.002), pytest.approx(0.001), False, True, False, False)  # the side with the face is the one that is formed
    assert out == {"feature": "Indent1", "body": "body:Indent1", "body_volume_mm3": 19016, "volume_change_mm3": 3016, "tool": "body:Block", "clearance_mm": 1,
                   "dimensions": {"thickness": "D1@Indent1", "clearance": "D2@Indent1"}}


@pytest.mark.parametrize("name, tool_face", [("Tray", "face@0,-10,0"), ("Indent1", "face@0,-9.6,0")])
def test_an_indent_in_a_named_body_and_with_a_rough_pick(monkeypatch, name, tool_face):
    """A body from a file, or one that was given a name, does not take that of the feature; a reference may be 0.5 mm off its face."""
    Pressed(monkeypatch, name=name)
    assert tools_features.indent(target="Tray", tool_face=tool_face, clearance=1, thickness=2)["body"] == f"body:{name}"


@pytest.mark.parametrize("part, given, says", [
    ({}, {"thickness": 0}, "Give the wall thickness"), ({}, {"cut": True}, "cut makes none"), ({}, {"tool_face": "face@0,2,0"}, "belongs to Tray itself"),
    ({}, {"tool_face": "edge@0,-10,0"}, "is not a face"), ({"kinds": (1, 0)}, {}, "Tray belongs to a surface body"), ({"kinds": (0, 1)}, {}, "face@0,-10,0 belongs to a surface body"),
    ({"fails": True}, {}, "touching it is not enough"), ({"error": "error: Unknown"}, {}, "stay inside its outline"), ({"near": 0.005}, {}, "bulged out on the other side"), ({"faults": 1}, {}, "faulty faces"), ({"volume": 16000.0}, {}, "changed nothing"),
])
def test_an_indent_that_is_not_as_asked_is_refused(monkeypatch, part, given, says):
    Pressed(monkeypatch, **part)
    with pytest.raises(SwError, match=says):
        tools_features.indent(**{"target": "Tray", "tool_face": "face@0,-10,0", "clearance": 1, "thickness": 2} | given)
