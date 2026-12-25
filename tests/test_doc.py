"""Documents, exports, markings and releases without SolidWorks: small stand-ins answer like its documents."""

import json
import shutil
import stat
import struct
import subprocess
import types
import zipfile
from pathlib import Path

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest
import pywintypes

from solidworks_mcp import (
    cli,
    mesh,
    pmi,
    registry,
    tools_assembly,
    tools_doc,
    tools_drawing,
    tools_inspect,
    tools_release,
    tools_sheetmetal,
)
from solidworks_mcp.config import Settings
from solidworks_mcp.errors import SwError

CONSTANTS = {
    "swDatumTag": 2, "swDatumTargetSym": 3, "swDisplayDimension": 4, "swGTol": 5, "swNote": 6, "swSFSymbol": 7, "swWeldSymbol": 8, "swAnnotationHidden": 3, "swTolNONE": 0, "swTolBASIC": 1,
    "swSaveAsOptions_Silent": 1, "swSaveAsOptions_Copy": 2, "swUnitSystem": 1, "swUnitSystem_MMGS": 4, "swUnitSystem_IPS": 3,
    "swDefaultTemplatePart": 8, "swDefaultTemplateAssembly": 9, "swDefaultTemplateDrawing": 10, "swFileLocationsDocumentTemplates": 6,
    "swOpenDocOptions_Silent": 1, "swOpenDocOptions_ReadOnly": 2, "swOpenDocOptions_OverrideDefaultLoadLightweight": 64, "swFileNotFoundError": 2,
    "swCustomInfoText": 30, "swCustomInfoDate": 64, "swComponentSuppressed": 0, "swCustomPropertyReplaceValue": 2, "swCustomPropertyDeleteAndAdd": 1, "swCustomInfoAddResult_AddedOrChanged": 0,
    "swCustomInfoDeleteResult_OK": 0, "swCustomInfoDeleteResult_NotPresent": 1, "swConfiguration_SheetMetal": 3, "swConfiguration_SpeedPak": 4,
    "swThisConfiguration": 1, "swSpecifyConfiguration": 3, "swExportOutputCoordinateSystem": 134,
    "swStepAP": 75, "swStepExportPreference": 142, "swAcisOutputAsSolidAndSurface": 0, "swStepExportAtomicSave": 786,
    "swGenericSaveError": 1, "swReadOnlySaveError": 2, "swFileNameEmpty": 4, "swFileNameContainsAtSign": 8, "swFileLockError": 16,
    "swFileSaveFormatNotAvailable": 32, "swFileSaveWithRebuildError": 64, "swFileSaveAsDoNotOverwrite": 128,
    "swFileSaveAsInvalidFileExtension": 256, "swFileSaveAsNoSelection": 512, "swFileSaveAsBadEDrawingsVersion": 1024,
    "swFileSaveAsNameExceedsMaxPathLength": 2048, "swFileSaveAsNotSupported": 4096, "swFileSaveRequiresSavingReferences": 8192,
    "swFileSaveAsDetachedDrawingsNotSupported": 16384, "swFileSaveDoNotUpgradeError": 32768, "swFileSaveIncompatibleItemsError": 65536,
}


class Properties:
    """Custom properties. As in SolidWorks, a number or a date (3, 64) refuses a value that is none, and is lost when
    text takes its place without being deleted first."""

    def __init__(self, **values):
        self.rows = {k: v if isinstance(v, tuple) else (30, v) for k, v in values.items()}

    def _key(self, name):
        return next((k for k in self.rows if k.lower() == name.lower()), name)

    def GetNames(self):
        return tuple(self.rows) or None

    def GetType2(self, name):
        return self.rows[self._key(name)][0]

    def Get6(self, name, cached):
        v = self.rows.get(self._key(name), (0, ""))[1]
        return (2, v, v, True, False)

    def Add3(self, name, kind, value, how):
        key = self._key(name)
        if how == 2 and key in self.rows and self.rows[key][0] != kind:
            self.rows[key] = (0, "")
        elif kind != 30 and not value[:1].isdigit():
            return 1
        else:
            self.rows[key] = (kind, value.replace("-", "/") if kind == 64 else value)
        return 0

    def Delete2(self, name):
        return 0 if self.rows.pop(self._key(name), None) else 1


class Doc:
    def __init__(self, path="", kind=1, title=None, visible=True, configurations=None, **properties):
        self.path, self.kind, self.title, self.Visible = str(path), kind, title or Path(str(path)).name, visible
        self.levels = {"": Properties(**properties), **{c: Properties(**p) for c, p in (configurations or {}).items()}}
        self.active = next(iter(configurations or {"Default": 0}))
        self.Extension = self
        self.saves, self.save_result, self.read_only, self.changed = 0, (True, 0, 0), False, False
        self.components, self.views, self.notes, self.sheets = [], [], {}, ["Sheet1"]
        self.sheet, self.revision_tables = "Sheet1", {}  # the active one, and the revision table of each that has one

    ConfigurationManager = property(lambda self: types.SimpleNamespace(ActiveConfiguration=types.SimpleNamespace(Name=self.active)))

    def ShowConfiguration2(self, name):
        """As in SolidWorks, False for the one that is active already and for one that is not there."""
        was, self.active = self.active, name if name in self.GetConfigurationNames() else self.active
        return was != self.active

    def GetConfigurationByName(self, name):
        parent = name.removesuffix("SM-FLAT-PATTERN")
        return types.SimpleNamespace(Name=name, Type=0 if parent == name else 3, GetParent=lambda: types.SimpleNamespace(Name=parent))

    GetPathName = lambda self: self.path  # noqa: E731
    GetTitle = lambda self: self.title  # noqa: E731
    GetType = lambda self: self.kind  # noqa: E731
    GetNext = lambda self: None  # noqa: E731
    GetSaveFlag = lambda self: self.changed  # noqa: E731
    SetSaveFlag = lambda self: setattr(self, "changed", True)  # noqa: E731
    IsOpenedReadOnly = lambda self: self.read_only  # noqa: E731
    GetConfigurationNames = lambda self: [c for c in self.levels if c] or ["Default"]  # noqa: E731
    CustomPropertyManager = lambda self, c: self.levels.setdefault(c, Properties())  # noqa: E731
    ForceRebuild3 = lambda self, top: True  # noqa: E731
    FirstFeature = lambda self: None  # noqa: E731
    GetAnnotations = lambda self: None  # noqa: E731
    IsExploded = lambda self: False  # noqa: E731
    NeedsRebuild2 = 0

    def Save3(self, *_):
        self.saves += 1
        if self.save_result[0]:
            self.changed = False
            if Path(self.path).is_file():  # every save gives a file with another checksum
                Path(self.path).write_text(f"{Path(self.path).read_text()}\nsaved")
        return self.save_result

    def SaveAs3(self, name, *_):
        Path(name).write_text("saved")
        self.path = name
        return True, 0, 0

    # an assembly
    GetLightWeightComponentCount = lambda self: 0  # noqa: E731
    GetComponents = lambda self, top: self.components  # noqa: E731

    # a drawing: views are given as (sheet, model, configuration)
    GetSheetNames = lambda self: self.sheets  # noqa: E731
    GetCurrentSheet = lambda self: self.Sheet(self.sheet)  # noqa: E731
    Sheet = lambda self, name: types.SimpleNamespace(GetName=lambda: name, RevisionTable=self.revision_tables.get(name))  # noqa: E731
    ActivateSheet = lambda self, name: setattr(self, "sheet", name)  # noqa: E731

    def GetViews(self):
        out = []
        for s in self.sheets:
            notes = [types.SimpleNamespace(GetText=lambda text=text: text) for text in self.notes.get(s, [])]
            annotations = [types.SimpleNamespace(GetType=lambda: 6, GetSpecificAnnotation=lambda n=n: n) for n in notes]
            sheet = types.SimpleNamespace(GetAnnotations=lambda a=annotations: a)
            views = [types.SimpleNamespace(GetAnnotations=lambda: None, ReferencedDocument=m, ReferencedConfiguration=c,
                                           GetReferencedModelName=lambda: "gone.sldprt") for on, m, c in self.views if on == s]
            out.append((sheet, *views))
        return out


def component(name, doc, configuration="", suppressed=False, path=""):
    return types.SimpleNamespace(Name2=name, GetModelDoc2=lambda: doc, GetPathName=lambda: doc.path if doc else str(path), IsVirtual=False,
                                 ReferencedConfiguration=configuration, GetSuppression2=lambda: 0 if suppressed else 2, IsHidden=lambda _: suppressed)


class FakeApp(types.SimpleNamespace):
    ActiveDoc = property(lambda self: next(iter(self.GetDocuments()), None))


class FakeSW:
    launch = True

    def __init__(self):
        self.C = types.SimpleNamespace(**CONSTANTS)
        self.docs, self.activated, self.templates, self.alive = [], [], {}, True
        self.app = FakeApp(GetDocumentDependencies2=self._refs, ReplaceReferencedDocument=self._replace, GetFirstDocument=self._first, GetDocuments=lambda: self.docs,
                           GetUserPreferenceStringValue=lambda k: self.templates.get(k, ""),
                           GetOpenDocumentByName=lambda p: next((d for d in self.docs if d.path.lower() == p.lower()), None))

    @staticmethod
    def _refs(path, all_levels, *_):
        """A stand-in for a model file lists the files it uses, one path in a line."""
        found = [r for r in Path(path).read_text().splitlines() if "\\" in r]
        deeper = [x for r in found if all_levels and "^" not in r and Path(r).exists() for x in FakeSW._refs(r, True) or ()]
        return [x for r in found for x in (Path(r).stem, r)] + deeper or None

    @staticmethod
    def _replace(path, old, new):
        text = Path(path).read_text()
        Path(path).write_text(text.replace(old, new))
        return old in text

    def _first(self):
        for d, following in zip(self.docs, [*self.docs[1:], None]):
            d.GetNext = lambda following=following: following
        return self.docs[0] if self.docs else None

    def session(self):
        return self.app if self.alive else None

    cast = staticmethod(lambda obj, iface: obj)
    cast_all = staticmethod(lambda objs, iface: list(objs or []))
    drawing = assembly = part = staticmethod(lambda doc: doc)
    rebuild = staticmethod(lambda doc: True)

    def active(self, kind=None):
        return self.docs[0]

    def activate(self, doc):
        assert self.alive, "this would start another SolidWorks"
        self.activated.append(doc)


@pytest.fixture
def sw(monkeypatch, tmp_path: Path):
    fake = FakeSW()
    for module in (tools_doc, tools_release, tools_sheetmetal, tools_assembly, tools_doc.g, pmi):
        monkeypatch.setattr(module, "SW", fake)
    monkeypatch.setattr(registry, "APP", None)
    fake.start = lambda **kw: registry.configure(Settings(workspace=tmp_path / "ws", **kw))
    fake.ws = tmp_path / "ws"
    fake.start(audit_enabled=False)
    return fake


# ------------------------------------------------------------------------------------------ documents by name


def test_a_document_is_only_found_by_what_was_said_of_it(sw):
    new, drawing = sw.ws / "new" / "bracket.SLDPRT", sw.ws / "bracket.SLDDRW"
    sw.docs = [Doc(drawing, 3, title="bracket - Sheet1")]
    assert tools_doc.find_doc("bracket") is sw.docs[0]
    for other in ("bracket.sldprt", str(sw.ws / "old" / "bracket.slddrw"), "old/bracket.slddrw"):  # the same stem, another file
        with pytest.raises(SwError, match="No open document named"):
            tools_doc.find_doc(other)
    sw.docs = [Doc(new), Doc(drawing, 3, title="bracket - Sheet1")]
    assert tools_doc.find_doc("bracket.sldprt") is sw.docs[0]
    assert tools_doc.find_doc("new/bracket.sldprt") is sw.docs[0]  # a path in the workspace, as the other tools take it
    assert tools_doc.find_doc(str(new).replace("\\", "/")) is sw.docs[0]
    with pytest.raises(SwError, match="matches several documents"):
        tools_doc.find_doc("bracket")


def test_a_file_that_is_open_through_a_junction_is_known_by_that(sw, tmp_path: Path):
    """As on a mapped drive: SolidWorks finds it by the path that it was opened with, and by no other."""
    z = tmp_path / "Z"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(z), str(sw.ws)], check=True, capture_output=True)
    sw.docs = [Doc(title="new part"), Doc(z / "Pin.SLDPRT"), Doc(tmp_path / "other" / "block.sldprt")]
    pin, block, top = sw.ws / "pin.sldprt", sw.ws / "block.sldprt", Doc(sw.ws / "top.sldasm", 2)
    for file in (pin, block, sw.ws / "top.sldasm", tmp_path / "other" / "block.sldprt"):
        file.parent.mkdir(exist_ok=True)
        file.write_text("")
    assert tools_doc.known_as(pin) == z / "Pin.SLDPRT" and tools_drawing._model_path("pin.sldprt") == z / "Pin.SLDPRT"
    assert tools_doc.known_as(block) == block and tools_drawing._model_path("block.sldprt") == block  # another file of that name is open
    assert tools_doc.same_file(z / "pin.sldprt", pin) and not tools_doc.same_file(z / "pin.sldprt", block)
    top.components = [component("pin-1", sw.docs[1])]
    sw.docs.append(top)
    assert tools_doc._users(str(pin)) == ["top.sldasm"]


def test_a_document_that_is_open_through_a_junction_is_found_by_its_path(sw, tmp_path: Path):
    z, pin = tmp_path / "Z", sw.ws / "sub" / "pin.sldprt"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(z), str(sw.ws)], check=True, capture_output=True)
    pin.parent.mkdir()
    pin.write_text("")
    sw.docs = [Doc(z / "sub" / "pin.sldprt")]
    for name in ("pin.sldprt", "sub/pin.sldprt", str(pin), str(z / "sub" / "pin.sldprt")):
        assert tools_doc.find_doc(name) is sw.docs[0]
    sw.docs[0].Visible = False
    with pytest.raises(SwError, match="has no window of its own"):
        tools_doc.find_doc("sub/pin.sldprt")


def test_a_document_without_a_window_is_named(sw):
    sw.docs = [Doc(sw.ws / "bracket.SLDDRW", 3, title="bracket - Sheet1"), Doc(sw.ws / "bracket.SLDPRT", visible=False)]
    with pytest.raises(SwError, match="has no window of its own.*open_document"):
        tools_doc.find_doc("bracket.sldprt")


def test_unsaved_documents_are_found_by_their_title(sw):
    sw.docs = [Doc(title="Part1"), Doc(title="motor", kind=2), Doc(title="nut.SLDPRT")]
    assert tools_doc.find_doc("Part1.sldprt") is sw.docs[0]
    assert tools_doc.find_doc("motor.step") is sw.docs[1]
    assert tools_doc.find_doc("nut.step") is tools_doc.find_doc("nut") is sw.docs[2]
    with pytest.raises(SwError, match="No open document"):
        tools_doc.find_doc("Part1.sldasm")


# ------------------------------------------------------------------------------------------ files


def test_saving_does_not_replace_another_file_unasked(sw):
    old = sw.ws / "plate.sldprt"
    old.write_text("last week's")
    doc = Doc(title="Part2")
    with pytest.raises(SwError, match="already exists.*overwrite=true"):
        tools_doc.save_target(doc, "plate", False)
    assert tools_doc.save_target(doc, "plate", True) == old.resolve()
    assert tools_doc.save_target(Doc(old), "plate.sldprt", False) == old.resolve()  # over its own file
    assert tools_doc.save_target(doc, "plate.sldasm", True) == old.resolve()  # the extension of its kind
    for folder in (".", "parts/..", '""', '"."'):
        with pytest.raises(SwError):
            tools_doc.save_target(doc, folder, False)
    with pytest.raises(SwError, match="must be saved as .sldprt"):
        tools_doc.save_target(doc, "plate.step", False)
    assert not list(sw.ws.parent.glob("*.sldprt"))


def test_a_save_tells_where_it_went(sw, tmp_path: Path):
    doc = Doc(tmp_path / "vault" / "wing.sldprt")
    sw.docs = [doc]
    assert "outside the server's allowed folders" in tools_doc.save_document()["note"]
    assert "note" not in tools_doc.save_document(path="wing.sldprt")
    (sw.ws / "releases" / "W" / "A").mkdir(parents=True)
    doc.path = str(sw.ws / "releases" / "W" / "A" / "wing.sldprt")
    with pytest.raises(SwError, match="issued file"):
        tools_doc.save_document()


def test_save_errors_are_named_by_the_save_error_enum(sw):
    assert tools_doc._save_errors(0) == ""
    assert tools_doc._save_errors(2).startswith("swReadOnlySaveError (")
    assert tools_doc._save_errors(1 | 16) == "swGenericSaveError, swFileLockError (another program has the file open)"
    assert tools_doc._save_errors(1 << 20) == "code 1048576"
    doc = Doc(sw.ws / "a.sldprt")
    doc.save_result = (False, 2, 0)
    with pytest.raises(SwError, match="swReadOnlySaveError.*save it under another name"):
        tools_doc.save_in_place(doc)


def test_templates_come_from_the_allowed_folders(sw, tmp_path: Path):
    default = tmp_path / "program data" / "Part.prtdot"
    default.parent.mkdir()
    default.write_text("")
    with pytest.raises(SwError, match="No default part template"):
        tools_doc.template_file("part", None)
    sw.templates[8] = str(default)
    assert tools_doc.template_file("part", None) == tools_doc.template_file("part", str(default)) == str(default)
    secret = default.with_name("secret.prtdot")
    secret.write_text("")
    with pytest.raises(SwError, match="outside the allowed folders"):
        tools_doc.template_file("part", str(secret))
    (sw.ws / "co.prtdot").write_text("")
    assert tools_doc.template_file("part", "co.prtdot") == str((sw.ws / "co.prtdot").resolve())  # from the workspace
    with pytest.raises(SwError, match="expected one of .drwdot"):
        tools_doc.template_file("drawing", "co.prtdot")


def test_templates_from_the_folders_set_in_solidworks(sw, tmp_path: Path, monkeypatch):
    here, below, beside = tmp_path / "Company", tmp_path / "Company" / "Metric", tmp_path / "Company2"
    for folder in (below, beside):
        folder.mkdir(parents=True)
    for p in (here / "a.prtdot", below / "b.prtdot", beside / "c.prtdot"):
        p.write_text("")
    sw.templates[6] = rf"\\server\cad\templates; {here}\ ;"
    network = []
    is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda p: (network.append(str(p)), False)[1] if str(p).startswith("\\\\") else is_file(p))
    get = tools_doc.template_file
    assert get("part", str(here / "a.prtdot")) == get("part", "a.prtdot") == get("part", str(here).upper() + "/A.PRTDOT").replace("COMPANY", "Company").replace(
        "A.PRTDOT", "a.prtdot").replace(str(tmp_path).upper(), str(tmp_path)) == str(here / "a.prtdot")
    assert get("part", str(below / "b.prtdot")) == get("part", "Metric/b.prtdot") == str(below / "b.prtdot")
    (sw.ws / "a.prtdot").write_text("")
    assert get("part", "a.prtdot") == str((sw.ws / "a.prtdot").resolve())  # the workspace goes first
    network.clear()
    for no in (str(beside / "c.prtdot"), str(here / ".." / "Company2" / "c.prtdot"), "../Company2/c.prtdot", r"\\other\cad\templates\a.prtdot"):
        with pytest.raises(SwError, match="outside the allowed folders.*template folders either .*Company"):
            get("part", no)
    assert not [p for p in network if "other" in p]
    with pytest.raises(SwError, match="expected one of .drwdot"):
        get("drawing", "a.prtdot")


def test_missing_files_are_named(sw):
    """An assembly without one of its parts opens as if nothing were wrong: only the error code tells."""
    plate, lost = Doc(sw.ws / "plate.sldprt"), sw.ws / "bolt.sldprt"
    top = Doc(sw.ws / "top.sldasm", 2)
    for d in (plate, top):
        Path(d.path).write_text("")
    top.components = [component("plate-1", plate), component("bolt-1", None, suppressed=True, path=lost), component("bolt-2", None, suppressed=True, path=lost)]
    assert tools_doc.missing_files(top) == {str(lost): ["bolt-1", "bolt-2"]}
    d = _drawing(sw, top)
    assert tools_doc.missing_files(d) == {str(lost): ["bolt-1", "bolt-2"]}  # through the assembly it shows
    sw.app.OpenDoc6 = lambda *a: (top, sw.code, 0)
    sw.code = 2
    out = tools_doc.open_document("top.sldasm")
    assert out["missing_files"] == {str(lost): ["bolt-1", "bolt-2"]} and "bolt.sldprt (bolt-1, bolt-2)" in out["warning"] and "load_notes" not in out
    sw.code = 0  # only a component that the user suppressed needs it
    assert not {"missing_files", "warning"} & set(tools_doc.open_document("top.sldasm"))
    sw.code = 4
    assert tools_doc.open_document("top.sldasm")["load_notes"] == ["error code 4"]
    lost.write_text("")
    assert tools_doc.missing_files(top) == {}


def _stl(*corners, text=False):
    if text:
        return "solid x\n" + "".join(f"facet normal 0 0 0\nouter loop\n{''.join(f'vertex {x} {y} {z}' + chr(10) for x, y, z in t)}endloop\nendfacet\n" for t in corners) + "endsolid"
    return b"solid but binary".ljust(80) + struct.pack("<I", len(corners)) + b"".join(struct.pack("<12fH", 0, 0, 0, *(v for p in t for v in p), 0) for t in corners)


def test_a_mesh_file_is_read_back(tmp_path: Path):
    facets = [((0, 0, 0), (10, 0, 0), (10, 5, 0)), ((-1, 0, 2.5), (0, 1, 0), (0, 0, 1))] * 15000 + [((0, 0, 0), (1, 1, 1), (0, -7, 0))]
    for name, data in (("b.stl", _stl(*facets)), ("t.stl", _stl(*facets[-3:], text=True).encode())):
        (tmp_path / name).write_bytes(data)
        m = mesh.read_mesh(tmp_path / name)
        assert (m.triangles, m.low, m.high, m.size, m.unit) == (len(facets) if name == "b.stl" else 3, [-1, -7, 0], [10, 5, 2.5], [11, 12, 2.5], None)
    model = """<model unit="inch" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources>
      <object id="1"><mesh><vertices><vertex x="0" y="0" z="0"/><vertex x="2" y="0" z="0"/><vertex x="0" y="1" z="0"/></vertices>
        <triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object>
      <object id="2"><components><component objectid="1"/><component objectid="1" transform="0 1 0 -1 0 0 0 0 1 10 0 0"/></components></object>
      </resources><build><item objectid="2" transform="1 0 0 0 1 0 0 0 1 0 0 3"/></build></model>"""  # the second one turned by 90 degrees
    with zipfile.ZipFile(tmp_path / "m.3mf", "w") as z:
        z.writestr("3D/3dmodel.model", model)
    m = mesh.read_mesh(tmp_path / "m.3mf")
    assert (m.triangles, m.low, m.high, m.unit) == (2, [0, 0, 3], [10, 2, 3], "inch")


def test_mesh_options_are_checked():
    check = tools_doc._mesh_options
    assert check(None) == check({}) == {}
    assert check({"keep_position": False}) == {"keep_position": False, "quality": None}
    assert check({"quality": "fine"}) == {"keep_position": True, "quality": "fine"}
    assert check({"deviation": 0.02}) == {"keep_position": True, "quality": "custom", "deviation": 0.02, "angle": 30.0}
    assert check({"quality": "custom", "angle": 10, "deviation": None}) == {"keep_position": True, "quality": "custom", "deviation": 1000.0, "angle": 10.0}
    for bad, why in (({"tolerance": 1}, "does not take tolerance; it takes quality, deviation"), ({"quality": "ultra"}, "'coarse', 'fine' or 'custom'"),
                     ({"quality": "fine", "angle": 5}, "neither with a preset"), ({"quality": "custom"}, "give deviation"), ({"angle": 45}, "from 0.5 to 30"),
                     ({"deviation": 0}, "from 0.0001 to 1000"), ({"deviation": "0.1"}, "is a number"), ({"keep_position": "no"}, "true or false")):
        with pytest.raises(SwError, match=why):
            check(bad)


def test_a_moved_mesh_is_told(tmp_path: Path):
    box = {"min": [-10, 0, 5], "size": [20, 20, 5]}  # a disc whose facets leave out a little on either side
    disc = [((-9.9, 0, 5), (9.9, 20, 10), (0, 0, 5))]
    (tmp_path / "a.stl").write_bytes(_stl(*disc))
    assert tools_doc._read_back(tmp_path / "a.stl", box) == {"triangles": 1, "size_mm": [19.8, 20, 5]}
    (tmp_path / "b.stl").write_bytes(_stl(*[tuple((x + 9.9, y, z) for x, y, z in t) for t in disc]))
    out = tools_doc._read_back(tmp_path / "b.stl", box)
    assert out["moved_mm"] == [10, 0, 0] and "Pass mesh={'keep_position': true}" in out["note"]
    out = tools_doc._read_back(tmp_path / "b.stl", box, kept=True)  # what is advised has been done already
    assert out["moved_mm"] == [10, 0, 0] and "keep_position" not in out["note"] and "output coordinate system in SolidWorks' own export options" in out["note"]
    (tmp_path / "c.stl").write_bytes(_stl())
    with pytest.raises(SwError, match="without a single triangle"):
        tools_doc._read_back(tmp_path / "c.stl", box)


def test_a_bad_name_is_refused_before_the_import(sw, monkeypatch):
    (sw.ws / "motor.step").write_text("")
    (sw.ws / "old.sldprt").write_text("")
    sw.app.LoadFile4 = lambda *a: pytest.fail("the file was imported")
    for name in ("motor.stl", "old.sldprt", "../motor.sldprt", "."):
        with pytest.raises(SwError):
            tools_doc.import_file("motor.step", save_as=name)


@pytest.fixture
def model(sw):
    """A part whose exports write small files as SolidWorks would."""
    part = Doc(sw.ws / "motor.sldprt")
    part.ClearSelection2 = lambda all_: None
    part.GetBodies2 = lambda kind, visible: [types.SimpleNamespace(Name="Boss-Extrude1", Visible=True)]
    part.GetMBDSTEP242Data = lambda: None
    options = {75: 214, 142: 1, 786: True}  # curves, and a file for each component
    part.wrote = []

    def save(path, *_):
        part.wrote.append((Path(path).name, dict(options)))
        Path(path).write_text(part.step)
        return True, 0, 0

    part.SaveAs3, part.step, part.options = save, "FILE_SCHEMA(('AUTOMOTIVE_DESIGN')); MANIFOLD_SOLID_BREP", options
    for n in ("IntegerValue", "Toggle"):
        setattr(sw.app, f"GetUserPreference{n}", options.get)
        setattr(sw.app, f"SetUserPreference{n}", options.__setitem__)
    sw.app.GetUserPreferenceStringValue = lambda option: part.frame
    part.frame = ""
    sw.docs = [part]
    return part


def test_an_export_says_that_it_replaced_a_file(sw, model):
    assert "replaced" not in tools_doc.export("a.step")
    out = tools_doc.export("a.step")
    assert out["replaced"] is True and out["step_protocol"] == "AP214" and out["solids"] == 1 and "pmi_warning" not in out
    model.GetAnnotations = lambda: [types.SimpleNamespace(GetType=lambda: 2)]
    assert "annotations of motor.sldprt (1) are not in this file" in tools_doc.export("a.step")["pmi_warning"]
    model.SaveAs3 = lambda *a: (True, 0, 0)  # says so, and leaves the old file
    for name in ("a.step", "a.x_t"):
        (sw.ws / name).write_text("old")
        with pytest.raises(SwError, match="SolidWorks wrote no file"):
            tools_doc.export(name)
        assert (sw.ws / name).read_text() == "old"


def test_an_export_tells_of_hidden_bodies(sw, model):
    body = lambda name, visible: types.SimpleNamespace(Name=name, Visible=visible)  # noqa: E731
    model.GetBodies2 = lambda kind, visible: [body("Boss-Extrude1", True), body("Tool", False), body("Old", False)]
    assert "Hidden and so not in the file: Tool, Old. Show what belongs in it and export again." in tools_doc.export("a.step")["warning"]
    assert "The file also has what is hidden: Tool, Old." in tools_doc.export("a.x_t")["warning"]  # only this format has them
    model.GetBodies2 = lambda kind, visible: [body("Boss-Extrude1", True)]
    assert "warning" not in tools_doc.export("a.step") and "warning" not in tools_doc.export("a.x_t")


def test_envelopes_and_what_is_hidden_in_an_assembly(sw):
    C = sw.C

    def part(name, hidden=False, envelope=False, suppressed=False, bodies=(), file="p"):
        return types.SimpleNamespace(
            Name2=name, IsHidden=lambda s: hidden, IsEnvelope=lambda: envelope, GetSuppression2=lambda: C.swComponentSuppressed if suppressed else -1,
            GetPathName=lambda: file, ReferencedConfiguration="Default", GetBodies2=lambda kind: [types.SimpleNamespace(Name=n, Visible=v) for n, v in bodies])

    def said(*parts, sfx=".step"):
        return tools_doc._shown_or_not(types.SimpleNamespace(GetComponents=lambda top: list(parts)), "assembly", sfx)

    assert said(part("a-1")) == ([], []) and said(part("room-1", envelope=True), sfx=".png") == ([], [])  # a picture shows what it shows
    envelopes, notes = said(part("room-1/wall-1"), part("room-1", envelope=True), part("a-1"))  # what is in it is not named again
    assert envelopes == ["room-1"] and len(notes) == 1 and "also has room-1: an envelope" in notes[0] and "edit_component(action='hide')" in notes[0]
    assert said(part("room-1", envelope=True, hidden=True), part("room-1/wall-1", hidden=True), part("room-2", envelope=True, suppressed=True)) == ([], [])
    _, (note,) = said(part("sub-1", hidden=True), part("sub-1/a-1", hidden=True), part("b-1", suppressed=True), part("c-1", bodies=[("Base", True), ("Tool", False)]),
                      part("c-2", bodies=[("Base", True), ("Tool", False)]))
    assert note.startswith("Hidden and so not in the file: sub-1, Tool in c-1. ")  # the second of the same part is not named again


def test_an_export_that_fails_leaves_the_older_file(sw, model):
    file, good = sw.ws / "a.step", "FILE_SCHEMA(('AUTOMOTIVE_DESIGN')); MANIFOLD_SOLID_BREP"
    tools_doc.export("a.step")
    model.step = "FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));"
    for name in ("a.step", "new.step"):  # a file without the solid is not left under the name that was asked for
        with pytest.raises(SwError, match="holds no solid geometry"):
            tools_doc.export(name)
    assert file.read_text() == good and sorted(p.name for p in sw.ws.iterdir()) == ["a.step"]
    model.step = good
    with file.open("rb"), pytest.raises(SwError, match="a.step cannot be replaced: it is open in another program"):
        tools_doc.export("a.step")
    file.chmod(0o444)
    try:
        with pytest.raises(SwError, match="a.step is read-only; nothing was written"):
            tools_doc.export("a.step")
    finally:
        file.chmod(0o666)
    assert tools_doc.export("a.step")["replaced"] is True and sorted(p.name for p in sw.ws.iterdir()) == ["a.step"]


def test_ap242_leaves_no_file_of_its_own_behind(sw, model):
    data = types.SimpleNamespace()
    model.GetMBDSTEP242Data = lambda: data
    said = {"r": 1}

    def publish(d):
        Path(d.PublishFileName).write_text(model.step)
        return said["r"]

    model.PublishSTEP242File2 = publish
    for said["r"], note in ((1, True), (0, False)):  # it failed after writing, and SolidWorks' own AP214 is taken; it worked
        out = tools_doc.export("a.step")
        assert ("AP242 not available" in out.get("note", "")) == note and [p.name for p in sw.ws.iterdir()] == ["a.step"]


def test_edited_material_values_are_kept(sw, monkeypatch, tmp_path):
    """The bundled database is copied into SolidWorks' folder once; what somebody changes there is theirs."""
    folder = tmp_path / "materials"
    monkeypatch.setattr(tools_doc, "_custom_material_dirs", lambda: [folder])
    copy, differs = tools_doc.ensure_bundled_materials()
    assert copy.read_bytes() == tools_doc.BUNDLED_DB.read_bytes() and not differs
    copy.write_bytes(copy.read_bytes().replace(b"\r\n", b"\n"))
    assert tools_doc.ensure_bundled_materials() == (copy, False)  # only the line ends
    copy.write_text("<mstns:materials xmlns:mstns='x'><classification name='c'><material name='CFRP tested'/></classification></mstns:materials>")
    assert tools_doc.ensure_bundled_materials() == (copy, True) and "CFRP tested" in copy.read_text()
    assert copy in tools_doc._material_dbs() and tools_doc.BUNDLED_DB not in tools_doc._material_dbs()  # the values that masses go by are the ones listed
    part = Doc(sw.ws / "p.sldprt")
    held = {}
    part.SetMaterialPropertyName2 = lambda c, db, name: held.update(name=name)
    part.GetMaterialPropertyName2 = lambda c: (held["name"], "db")
    sw.docs = [part]
    out = tools_doc.set_material("CFRP tested", database="aerospace materials")
    assert f"The values are those of {copy}, which differs" in out["note"]
    assert tools_doc.set_material("cfrp", database="Aerospace Materials.sldmat") | {"note": ""} == {"material": "CFRP tested", "database": "aerospace materials", "note": ""}
    for database in ("", str(copy), str(copy).upper()):
        assert tools_doc.set_material("CFRP tested", database=database)["database"] == "aerospace materials"
    with pytest.raises(SwError, match="is not one of the material databases SolidWorks reads: .*File Locations"):  # another file of that name
        tools_doc.set_material("CFRP tested", database=str(tmp_path / "old" / copy.name))
    for name, database, told in (("CFRP tested", "nonsense", "No material database 'nonsense'. There are: .*aerospace materials"), ("6061", "aerospace materials", "No material named '6061' in aerospace")):
        with pytest.raises(SwError, match=told):  # SolidWorks would take both without a word
            tools_doc.set_material(name, database=database)


def test_an_export_tells_of_the_users_own_output_frame(sw, model, monkeypatch):
    kinds = {"CNC zero": "CoordSys", "Boss1": "Extrusion"}
    monkeypatch.setattr(tools_doc.g, "feature_by_name", lambda doc, n: types.SimpleNamespace(Name=n, GetTypeName2=lambda: kinds[n]) if n in kinds else None)
    for model.frame, told in (("CNC zero", True), ("Boss1", False), ("-- default --", False)):
        assert ("name CNC zero as the output coordinate system" in tools_doc.export("a.step").get("warning", "")) == told


def test_ap242_and_the_users_own_output_frame(sw, model, monkeypatch):
    """Whether publishing follows that option is read from the corners in the file."""
    monkeypatch.setattr(tools_doc.g, "feature_by_name", lambda doc, n: types.SimpleNamespace(Name=n, GetTypeName2=lambda: "CoordSys") if n == "CS1" else None)
    monkeypatch.setattr(tools_doc.g, "vertices", lambda doc: [types.SimpleNamespace(GetPoint=lambda p=p: p) for p in ((0, 0, 0), (0.0254, 0, 0), (0, 0.0508, 0.01))])
    monkeypatch.setattr(tools_inspect, "_frame", lambda doc, n: ((0, 0, 0.1), ((0, 1, 0), (1, 0, 0), (0, 0, -1))))
    model.frame, data = "CS1", types.SimpleNamespace()
    model.GetMBDSTEP242Data = lambda: data
    model.PublishSTEP242File2 = lambda d: Path(d.PublishFileName).write_text(model.step) * 0
    as_modelled, in_cs1 = ("0.,0.,0.", "25.4,0.,0.", "0.,50.8,10."), ("0.,0.,100.", "0.,25.4,100.", "50.8,0.,90.")
    mm = "SI_UNIT(.MILLI.,.METRE.)"
    own, follows, unknown = "AP242 publishing did not follow that: the file has the origin and axes of the model", "so the file has its origin and axes and not the model's", "could not be read back"
    for unit, points, said in ((mm, as_modelled, own), (mm, in_cs1, follows), (mm, ("1.,2.,3.",), unknown), (f"{mm} MAPPED_ITEM", as_modelled, unknown),
                               ("SI_UNIT($,.METRE.) CONVERSION_BASED_UNIT('INCH',#1)", ("0.,0.,0.", "1.,0.,0.", "0.,2.,0.393701"), own)):
        model.step = f"FILE_SCHEMA(('AP242_MANAGED_MODEL_BASED_3D_ENGINEERING_MIM_LF')); MANIFOLD_SOLID_BREP {unit} " + " ".join(f"CARTESIAN_POINT('',({p}))" for p in points)
        out = tools_doc.export("a.step", step_ap="242")
        assert out["step_protocol"] == "AP242" and said in out["warning"] and out["warning"].count("CS1") == (3 if said == own else 1)
    model.kind = 2  # the parts of an assembly have frames of their own
    assert unknown in tools_doc.export("a.step", step_ap="242")["warning"]
    model.frame = ""
    assert "warning" not in tools_doc.export("a.step", step_ap="242")
    with pytest.raises(SwError, match="no coordinate system setting for publishing STEP AP242.*use step_ap='214'"):
        tools_doc.export("a.step", step_ap="242", coordinate_system="CS1")


def test_a_mesh_is_only_told_to_have_moved_when_nobody_asked_for_it(sw, model, monkeypatch):
    monkeypatch.setattr(tools_doc.g, "feature_by_name", lambda doc, n: types.SimpleNamespace(Name=n, GetTypeName2=lambda: "CoordSys") if n == "CS1" else None)
    monkeypatch.setattr(tools_inspect, "bounding_box", lambda: {"min": [0, 0, 0], "size": [10, 20, 5]})
    monkeypatch.setitem(tools_doc._MESH_UNIT_PREFS, ".stl", "swStlUnits")
    vars(sw.C).update(swStlUnits=211, swMM=0, swSTLDontTranslateToPositive=71, swSTLComponentsIntoOneFile=72)
    model.options.update({211: 3, 71: False})
    seen = []

    def save(path, *_):
        seen.append((model.frame, model.options[71]))
        Path(path).write_bytes(_stl(((0, 0, 100), (10, 20, 105), (0, 0, 100))))
        return True, 0, 0

    model.SaveAs3, sw.app.SetUserPreferenceStringValue = save, lambda option, v: setattr(model, "frame", v)
    out = tools_doc.export("a.stl", coordinate_system="CS1")
    assert not {"moved_mm", "note", "warning"} & {*out} and out["coordinate_system"] == "CS1" and seen == [("CS1", True)] and model.frame == ""
    model.frame = "CS1"  # the user's own: the warning names it, and nobody is told to do what was done
    out = tools_doc.export("a.stl", mesh={"keep_position": True})
    assert out["moved_mm"] == [0, 0, 100] and "Pass mesh=" not in out["note"] and "name CS1 as the output coordinate system" in out["warning"]


def _flatten(doc, *configurations):
    """Leave a part flat in these configurations."""
    doc.FirstFeature = lambda: types.SimpleNamespace(
        Name="Flat-Pattern1", GetTypeName2=lambda: "FlatPattern", GetNextFeature=lambda: None,
        IsSuppressed2=lambda which, names: ((doc.active if which == 1 else names.value[0]) not in configurations,))


def test_a_part_shown_flat_is_told_of_when_it_goes_out(sw, model):
    assert not {"warning"} & {*tools_doc.export("a.step"), *tools_doc.save_document()}
    _flatten(model, "Default")
    told = "The part is shown flat (Flat-Pattern1), so this is its blank and not its finished shape. Fold it with flat_pattern(action='fold')."
    assert tools_doc.export("a.step")["warning"] == tools_doc.save_document()["warning"] == told and model.saves == 2
    assert "warning" not in tools_doc.export("a.png")  # which can be wanted of the blank
    _flatten(model, "-001SM-FLAT-PATTERN")
    model.active = "-001SM-FLAT-PATTERN"  # to fold this one would spoil the flat view on a drawing
    said = tools_doc.export("a.step")["warning"]
    assert "activate -001 (configurations action='activate')" in said and "action='fold'" not in said


def test_flat_parts_of_an_assembly_are_told_of(sw):
    tray, other = Doc(sw.ws / "tray.sldprt", configurations={"-001": {}, "-002": {}}), Doc(sw.ws / "lid.sldprt")
    top = Doc(sw.ws / "top.sldasm", 2)
    _flatten(tray, "-002", "-002SM-FLAT-PATTERN")
    top.components = [component("lid-1", other, "Default"), component("tray-1", tray, "-001"), component("gone-1", None, path=sw.ws / "gone.sldprt")]
    sw.docs = [top]
    assert tools_doc._left_unfolded(top) is None  # it is used in a configuration that is formed, whichever is active in its file
    top.components += [component("tray-2", tray, "-002", suppressed=True), component("tray-3", tray, "-002SM-FLAT-PATTERN"), component("sub-1", Doc(sw.ws / "sub.sldasm", 2))]
    assert tools_doc._left_unfolded(top) is None  # one is not there, the other is meant to be flat
    top.components += [component("tray-4", tray, "-002"), component("sub-1/tray-1", tray, "-002")]
    _flatten(other, "Default")
    said = tools_doc.save_document()["warning"]
    assert "finished shape: lid.sldprt (shown flat: Flat-Pattern1); tray.sldprt, configuration -002 (shown flat: Flat-Pattern1). Open the part" in said


@pytest.fixture
def exploded(sw, model):
    """An assembly that is shown exploded; `seen` has how it was shown when each file was written."""
    top = model
    top.path, top.kind, top.shown, top.seen, write = str(sw.ws / "top.sldasm"), 2, True, [], model.SaveAs3
    top.IsExploded, top.GetExplodedViewNames = lambda: top.shown, lambda: ("Exploded View1",)
    top.ShowExploded2 = lambda show, name: setattr(top, "shown", show and name == "Exploded View1")

    def save(path, *a):
        top.seen.append((Path(path).suffix, top.shown))
        return write(path, *a)

    top.SaveAs3 = save
    return top


def test_an_exploded_assembly_goes_out_as_assembled(sw, exploded):
    for name in ("a.step", "a.x_t"):
        out = tools_doc.export(name)
        assert "shown exploded; the file has it as assembled" in out["note"] and exploded.shown is True
    assert "AP242 not available" in tools_doc.export("a.step")["note"]  # and what else there is to say
    exploded.GetConfigurationNames = lambda: ["Default"]
    assert "note" not in tools_doc.export("a.png")  # a picture shows it as it is
    assert exploded.seen == [(".step", False), (".x_t", False), (".step", False), (".png", True)]
    exploded.ShowExploded2 = lambda show, name: setattr(exploded, "shown", False)
    assert "SolidWorks did not explode it again" in tools_doc.export("a.x_t")["note"]
    assert "note" not in tools_doc.export("a.x_t") and exploded.shown is False  # it was not exploded this time


def test_an_export_that_fails_leaves_the_assembly_exploded(sw, exploded):
    (sw.ws / "a.x_t").write_text("old")
    exploded.SaveAs3 = lambda *a: (False, 1, 0)
    with pytest.raises(SwError, match="Export to a.x_t failed"):
        tools_doc.export("a.x_t")
    assert exploded.shown is True and (sw.ws / "a.x_t").read_text() == "old"
    exploded.ShowExploded2 = lambda show, name: False  # and one that does not collapse
    with pytest.raises(SwError, match="did not collapse it; nothing was written"):
        tools_doc.export("a.x_t")
    assert (sw.ws / "a.x_t").read_text() == "old"


def test_a_step_file_holds_the_solids_of_the_model(sw, model):
    tools_doc.export("a.step")
    assert model.wrote == [("a.step", {75: 214, 142: 0, 786: False})] and model.options == {75: 214, 142: 1, 786: True}  # not by the user's options
    asm = Doc(sw.ws / "top.sldasm", 2)
    part = lambda bodies, hidden=False: types.SimpleNamespace(GetBodies2=lambda kind: bodies, IsHidden=lambda suppressed: hidden)
    empty = {"step_protocol": "AP214", "solids": 0, "faces": 0}
    for parts, ok in (([part(None), part(["body"])], False), ([part(None), part(["body"], hidden=True)], True), ([], True)):  # surfaces only, or nothing to show
        asm.components = parts
        if ok:
            assert tools_doc._check_step(asm, empty) == empty
        else:
            with pytest.raises(SwError, match="holds no solid geometry"):
                tools_doc._check_step(asm, empty)
    model.step = "FILE_SCHEMA(('AUTOMOTIVE_DESIGN')); COMPOSITE_CURVE"
    with pytest.raises(SwError, match="holds no solid geometry"):
        tools_doc.export("b.step")


def test_closing_what_an_open_assembly_uses_discards_nothing(sw):
    """SolidWorks closes the window of such a part and keeps it as it is; a part without a window goes with the assembly."""
    part, top, other = Doc(sw.ws / "plate.sldprt"), Doc(sw.ws / "top.sldasm", 2), Doc("", 2, title="Assem1")
    sw.ws.mkdir(exist_ok=True)
    (sw.ws / "top.sldasm").write_text(part.path.upper())
    other.components = [component("plate-1", part)]

    def close(name):
        doc = next(d for d in sw.docs if name in (d.path, d.title))
        doc.Visible = doc.changed = False  # its mark goes with the window
        users = top in sw.docs and top.Visible
        sw.docs = [d for d in sw.docs if d.Visible or (d is part and users)]

    sw.app.CloseDoc = close
    sw.docs, part.changed = [part, top, other], True
    out = tools_doc.close_document("plate.sldprt")
    assert out["discarded_changes"] is False and "plate.sldprt is still used by top.sldasm and Assem1" in out["note"] and part in sw.docs
    tools_doc.close_document("Assem1")
    out = tools_doc.close_document("top.sldasm", save=True)
    assert out["discarded_changes"] is False and "plate.sldprt, loaded only for this document, had unsaved changes, which went with it" in out["note"] and sw.docs == []
    part.Visible, sw.docs = True, [part]
    assert tools_doc.close_document("plate.sldprt") == {"closed": "plate.sldprt", "discarded_changes": True}


# ------------------------------------------------------------------------------------------ properties and equations


def test_a_property_of_another_type_takes_the_new_value(sw):
    p = Properties(ReleaseDate=(64, "1/1/2020"), Revision=(3, "7"))
    tools_doc.write_property(p, "releasedate", "2026-12-23")
    tools_doc.write_property(p, "Revision", "8")
    assert p.rows == {"ReleaseDate": (64, "2026/12/23"), "Revision": (3, "8")}
    tools_doc.write_property(p, "Revision", "B")  # no number: it has to become text
    assert p.rows["Revision"] == (30, "B")
    p.Add3 = lambda *a: 1
    with pytest.raises(SwError, match="did not take 'B' for the property Revision"):
        tools_doc.write_property(p, "Revision", "B")


def _wanders(doc, configuration):
    """Working out a property of this configuration leaves it active, as the help page of Get6 warns."""
    level = doc.levels[configuration]
    get = level.Get6
    level.Get6 = lambda name, cached: (cached or doc.ShowConfiguration2(configuration), get(name, cached))[1]


def test_reading_a_property_leaves_the_configuration_active_that_was(sw):
    part = Doc(sw.ws / "brk.sldprt", configurations={"-001": {}, "-002": {"PartNo": "BRK-2"}})
    sw.docs = [part]
    _wanders(part, "-002")
    assert tools_doc.custom_properties(configuration="-002")["properties"] == {"PartNo": "BRK-2"} and part.active == "-001"
    show = part.ShowConfiguration2
    part.ShowConfiguration2 = lambda name: name == "-002" and show(name)
    with pytest.raises(SwError, match="went to configuration -002 to read a property, and did not go back to -001. Activate it"):
        tools_doc.custom_properties(configuration="-002")


def test_a_property_is_an_unsaved_change(sw):
    part = Doc(sw.ws / "a.sldprt", PartNo="P-1")
    sw.docs = [part]
    tools_doc.custom_properties()
    assert not part.changed
    for value in ("P-2", ""):
        part.changed = False
        tools_doc.custom_properties(set={"PartNo": value})
        assert part.changed


def test_marked_means_what_an_export_goes_by(sw):
    part = Doc(sw.ws / "a.sldprt", configurations={"Default": {}, "-002": {"ExportControl": "ITAR"}}, ExportControl="EAR99")
    sw.docs = [part]
    assert tools_doc.custom_properties()["marking"] == "EAR99"
    assert tools_doc.custom_properties(configuration="-002")["marking"] == "ITAR"
    part.active = "-002"
    assert tools_doc.custom_properties()["marking"] == tools_doc.marking(part) == "ITAR"
    assert tools_doc.custom_properties(configuration="Default") | {"properties": 0} == {
        "configuration": "Default", "properties": 0, "marking_property": "ExportControl", "marked": True, "marking": "EAR99"}
    with pytest.raises(SwError, match="No configuration named '-003'"):
        tools_doc.custom_properties(set={"a": "b"}, configuration="-003")


def test_only_missing_names_make_an_equation_unresolved():
    eqs = [('"T" = 2.5mm', True), ('"Mass" = "SW-Mass"', True), ('"Cut-Extrude1" = "suppressed"', False),
           ('"Rib" = IIF("t" > 1, "suppressed", "unsuppressed")', False), ('"D1@Sketch1" = "D2@Sketch1" * 2', False),
           ('"N" = "Qty" * 2', True), ('"D3@Sketch1" = "T" \' was "Old"', False), ('"D4@Sketch1" = "Width" / 2', False), ('"X"', False)]
    assert tools_doc.unresolved_equations(eqs, ["qty"]) == ['"D4@Sketch1" = "Width" / 2']
    assert '"N" = "Qty" * 2' in tools_doc.unresolved_equations(eqs)


# ------------------------------------------------------------------------------------------ markings


@pytest.mark.parametrize("text, mark, shown", [
    ("FINISH PER MILITARY SPEC MIL-A-8625", "ITAR", False),
    ("LINEAR: +/-0.1", "EAR", False),
    ("BEARING, CLEAR, YEAR", "EAR", False),
    ("EAR990", "EAR99", False),
    ("This drawing is EAR99.", "EAR99", True),
    ("export control: itar", "ITAR", True),
    ("ITAR - USML\r\nCAT XI", "ITAR - USML CAT XI", True),
    ("(ITAR)", "ITAR", True),
    ("ITAR (22 CFR 120-130)", "ITAR (22 CFR 120-130)", True),
    ("anything", "", False),
])
def test_a_marking_is_shown_as_whole_words(text, mark, shown):
    assert tools_doc.shows_marking(text, mark) is shown


def _drawing(sw, *models, own="", notes=("",), sheets=("Sheet1",)):
    d = Doc(sw.ws / "d.slddrw", 3, **({"ExportControl": own} if own else {}))
    d.sheets = list(sheets)
    d.notes = {s: [n] for s, n in zip(sheets, notes)}
    d.views = [(sheets[0], m, "") for m in models]
    return d


def test_every_drawing_format_needs_the_marking_on_its_sheets(sw):
    sw.start(audit_enabled=False, require_marking=True)
    itar = Doc(sw.ws / "a.sldprt", ExportControl="ITAR")
    plain = Doc(sw.ws / "b.sldprt")
    for sfx in (".pdf", ".dxf", ".dwg", ".edrw", ".tif", ".png", ".jpg"):
        with pytest.raises(SwError, match="no 'ExportControl' custom property"):
            tools_doc.export_marking(_drawing(sw, plain), sfx)
        with pytest.raises(SwError, match="'ITAR' is not shown on Sheet1.*PRPSHEET"):
            tools_doc.export_marking(_drawing(sw, itar), sfx)
        assert tools_doc.export_marking(_drawing(sw, itar, notes=["ITAR"]), sfx) == ("ITAR", [])
    with pytest.raises(SwError, match="no 'ExportControl'"):
        tools_doc.export_marking(plain, ".step")
    assert tools_doc.export_marking(plain, ".png") == ("", [])  # a picture of a model is free
    two = _drawing(sw, itar, notes=["ITAR", "no"], sheets=["Sheet1", "Sheet2"])
    with pytest.raises(SwError, match="not shown on Sheet2"):
        tools_doc.export_marking(two, ".dxf")
    assert tools_doc.export_marking(two, ".dxf", all_sheets=False)[1] == []


def test_a_drawing_is_compared_with_everything_it_shows(sw):
    itar, ear = Doc(sw.ws / "a.sldprt", ExportControl="ITAR"), Doc(sw.ws / "b.sldprt", ExportControl="EAR99")
    mark, said = tools_doc.export_marking(_drawing(sw, itar, own="EAR99", notes=["EAR99"]), ".pdf")
    assert mark == "EAR99" and "marked differently from the drawing (EAR99): a.sldprt: ITAR" in said[0]
    # its models disagree: every marking has to be on the sheets, and where markings are required it needs its own
    mark, said = tools_doc.export_marking(_drawing(sw, ear, itar, notes=["EAR99"]), ".pdf")
    assert mark == "EAR99, ITAR" and "'ITAR' is not shown" in said[0] and "a.sldprt: ITAR, b.sldprt: EAR99" in said[1]
    sw.start(audit_enabled=False, require_marking=True)
    with pytest.raises(SwError, match="its models are marked differently .a.sldprt: ITAR, b.sldprt: EAR99"):
        tools_doc.export_marking(_drawing(sw, ear, itar, notes=["EAR99 ITAR"]), ".pdf")
    # the components of an assembly it shows count as well, and a model that is not loaded cannot be judged
    asm = Doc(sw.ws / "c.sldasm", 2, ExportControl="EAR99")
    asm.components = [component("a-1", itar), component("b-1", ear), component("x-1", None, suppressed=True)]
    said = tools_doc.export_marking(_drawing(sw, asm, notes=["EAR99"]), ".pdf")[1]
    assert len(said) == 1 and "a.sldprt: ITAR;" in said[0]
    with pytest.raises(SwError, match="marking of gone.sldprt could not be read"):
        tools_doc.export_marking(_drawing(sw, None, own="EAR99", notes=["EAR99"]), ".pdf")


def test_components_that_cannot_be_looked_at_are_named(sw):
    asm = Doc(sw.ws / "c.sldasm", 2, ExportControl="EAR99")
    family = Doc(sw.ws / "f.sldprt", configurations={"-001": {}, "-002": {"ExportControl": "ITAR"}}, ExportControl="EAR99")
    asm.components = [component("f-1", family, "-001"), component("f-2", family, "-002"), component("lost-1", None)]
    mark, said = tools_doc.export_marking(asm, ".step")
    assert mark == "EAR99" and "marking of lost-1 could not be read" in said[0] and "(EAR99): f.sldprt (-002): ITAR;" in said[1]
    sw.start(audit_enabled=False, require_marking=True)
    with pytest.raises(SwError, match="Export blocked: The marking of lost-1"):
        tools_doc.export_marking(asm, ".step")


# ------------------------------------------------------------------------------------------ release


def test_revision_order():
    rising = ["-", "01", "2", "10", "A", "A1", "A2", "A10", "B", "P1", "Z", "AA", "AB1"]
    assert sorted(reversed(rising), key=tools_release._rev_key) == rising
    for odd in ("1A", "A1B", "A-1-2", "--"):  # accepted as revisions, so they need a place too
        assert tools_release._rev_key(odd) is not None


def _rows(*released, part="BRK-1"):
    return [{"part_no": part, "revision": r} for r in released]


def test_revision_follows_the_last_release():
    check = tools_release._check_revision
    assert check("A", "BRK-1", [], None) == []
    assert check("B", "BRK-1", _rows("A", "A", "A1"), None) == ["A", "A1"]
    with pytest.raises(SwError, match="already released"):
        check("A", "BRK-1", _rows("A", "B"), None)
    with pytest.raises(SwError, match="does not come after BRK-1's last release P1.*after='P1'"):
        check("A", "BRK-1", _rows("P1"), None)
    assert check("A", "BRK-1", _rows("P1"), "p1") == ["P1"]
    assert check("B", "BRK-1", _rows("P1", "A"), None) == ["P1", "A"]  # what was released last counts, not what sorts last
    with pytest.raises(SwError, match="which is A"):
        check("A1", "BRK-1", _rows("P1", "A"), "P1")


def test_part_numbers_that_share_a_folder(tmp_path: Path):
    log = tmp_path / "release_log.csv"
    row = {k: "x" for k in tools_release._LOG_FIELDS}
    tools_release._write_log(log, [row | {"part_no": "BRK/1001", "revision": "A"}])
    tools_release._write_log(log, [row | {"part_no": "other", "revision": "C"}])
    history = tools_release._history(log, "BRK 1001")
    assert [r["revision"] for r in history] == ["A"]
    with pytest.raises(SwError, match="same folder as BRK/1001"):
        tools_release._check_revision("B", "BRK 1001", history, None)
    assert tools_release._check_revision("B", "brk/1001", history, None) == ["A"]
    for nothing in ("..", ".", "///", " "):
        with pytest.raises(SwError, match="gives no folder name"):
            tools_release._folder_name(nothing)
    (tmp_path / "A").mkdir()
    tools_release._check_folder(tmp_path / "A", "BRK", "A")
    (tmp_path / "A" / "manifest.json").write_text(json.dumps({"part_no": "BRK/1001"}))
    with pytest.raises(SwError, match="already holds an issued release of BRK/1001"):
        tools_release._check_folder(tmp_path / "A", "BRK", "A")


def test_a_log_row_starts_on_its_own_line(tmp_path: Path):
    log = tmp_path / "release_log.csv"
    row = {k: "x" for k in tools_release._LOG_FIELDS}
    tools_release._write_log(log, [row | {"part_no": "P", "revision": "A"}])
    log.write_bytes(log.read_bytes().rstrip())  # as an editor may leave it
    tools_release._write_log(log, [row | {"part_no": "P", "revision": "B"}])
    assert [r["revision"] for r in tools_release._history(log, "P")] == ["A", "B"]


def test_the_model_to_release(sw):
    a, b, c = (Doc(sw.ws / f"{n}.sldprt") for n in "abc")
    drawing = _drawing(sw, c, sheets=["Tables", "Sheet1"])
    drawing.views = [("Sheet1", c, "")]  # not on the active sheet
    Path(drawing.path).write_text("")
    sw.docs = [drawing, a, b, c]
    assert tools_release._documents(None) == (c, drawing)
    sw.docs = [a, drawing, b, c]  # a part is active
    assert tools_release._documents(None) == (a, None)
    with pytest.raises(SwError, match="d.slddrw does not show the active document, a.sldprt, but c.sldprt"):
        tools_release._documents("d.slddrw")
    drawing.views = [("Sheet1", b, ""), ("Sheet1", a, "")]
    assert tools_release._documents("d.slddrw") == (a, drawing)
    sw.docs = [drawing, a, b]
    with pytest.raises(SwError, match="several models .b.sldprt, a.sldprt.*drawing="):
        tools_release._documents(None)


@pytest.fixture
def frame(sw, monkeypatch):
    """An assembly of a plate and a bolt from another folder, with the files on disk; its exports write small files."""
    plate, bolt = Doc(sw.ws / "plate.sldprt", PartNo="PLT-1"), Doc(sw.ws / "std" / "bolt.sldprt")
    top = Doc(sw.ws / "top.sldasm", 2, PartNo="TOP-1")
    Path(bolt.path).parent.mkdir()
    Path(plate.path).write_text("plate")
    Path(bolt.path).write_text("bolt")
    Path(top.path).write_text(f"{plate.path}\n{bolt.path}\nC:\\Temp\\clip^top.sldprt\n")
    top.components = [component("plate-1", plate), component("bolt-1", bolt), component("bolt-2", bolt), component("x-1", None, suppressed=True, path=sw.ws / "x.sldprt")]
    sw.docs = [top, plate, bolt]
    monkeypatch.setattr(tools_release, "_rebuild_errors", lambda d, rebuild=True: [])
    monkeypatch.setattr(tools_release, "export", lambda path, step_ap="auto", mesh=None: {"file": str(Path(path).write_text("issued"))})
    log = sw.ws / "releases" / "release_log.csv"
    log.parent.mkdir()

    def issued(doc, rev, part_no):
        row = {k: "x" for k in tools_release._LOG_FIELDS}
        tools_release._write_log(log, [row | {"part_no": part_no, "revision": rev, "file": f"C:\\old\\releases\\{part_no}\\{rev}\\{Path(doc.path).name}",
                                              "sha256": tools_release._sha256(Path(doc.path))}])

    return types.SimpleNamespace(top=top, plate=plate, bolt=bolt, issued=issued, release=lambda rev="A", **kw: tools_release.release(rev, "FIRST", "QA", exports=["step"], **kw))


def test_an_assembly_is_released_with_released_components(frame):
    frame.issued(frame.plate, "A", "PLT-1")
    Path(frame.plate.path).write_text("plate with another hole")
    with pytest.raises(SwError, match=r": plate.sldprt \(PLT-1\) was saved again after its release A; bolt.sldprt \(bolt\) is not released. Release them first"):
        frame.release(components="check")
    assert frame.top.saves == 0
    frame.issued(frame.plate, "B", "PLT-1")
    frame.issued(frame.bolt, "A", "bolt")
    done = frame.release(components="check")
    assert done["components"] == {"plate.sldprt": "PLT-1 B", "bolt.sldprt": "bolt A"}
    manifest = json.loads((Path(done["folder"]) / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["components"][1]["sha256"] == tools_release._sha256(Path(frame.bolt.path))
    assert "components" not in frame.release("B")  # not asked for


def test_an_assembly_is_issued_with_its_files(frame, sw):
    done = frame.release(components="pack")
    folder = Path(done["folder"]) / "assembly_files"
    assert sorted(p.name for p in folder.iterdir()) == ["bolt.sldprt", "plate.sldprt", "top.sldasm"]
    assert (folder / "top.sldasm").read_text().splitlines()[:2] == [str(folder / "plate.sldprt"), str(folder / "bolt.sldprt")]
    assert (folder / "plate.sldprt").read_text() == "plate" and not (folder / "plate.sldprt").stat().st_mode & stat.S_IWRITE
    assert done["components"] == {"plate.sldprt": "not released", "bolt.sldprt": "not released"} and done["assembly_files"] == ["bolt.sldprt", "plate.sldprt", "top.sldasm"]
    assert [f["file"] for f in done["files"]] == ["top.sldasm", "TOP-1_A.step"]
    assert tools_release.release_status("TOP-1")["ok"]
    assert tools_release._released_as(tools_release._sha256(folder / "bolt.sldprt"), "bolt", tools_release._log_rows(sw.ws / "releases" / "release_log.csv"))[
        "state"] == "not released"  # going along with an assembly is no release

    for answer in (False, True):  # it says so, or the references are still the old ones
        sw.app.ReplaceReferencedDocument = lambda *a, answer=answer: answer
        sw.docs = [frame.top]
        with pytest.raises(SwError, match="would still use .*plate.sldprt.*Nothing was released"):
            frame.release("B", components="pack")
        assert not Path(done["folder"]).with_name("B").exists()
    whole = Path(frame.top.path).read_text()
    Path(frame.top.path).write_text(whole.replace("clip^top.sldprt", "Kit^top.sldasm"))
    with pytest.raises(SwError, match="sub-assembly Kit is kept inside top.*save_out"):
        frame.release("B", components="pack")
    Path(frame.top.path).write_text(whole)
    (sw.ws / "other").mkdir()
    (sw.ws / "other" / "plate.sldprt").write_text("")
    Path(frame.bolt.path).write_text(str(sw.ws / "other" / "plate.sldprt"))
    with pytest.raises(SwError, match="have the same name"):
        frame.release("B", components="pack")


def test_the_markings_of_all_files_that_go_out_count(frame, sw, monkeypatch):
    """A packed set holds files that no export shows, and the native files go out whatever the exports are."""
    files = {n: Doc(sw.ws / f"{n}.sldprt", ExportControl="ITAR") for n in ("spare", "base", "other")}
    for d in files.values():
        Path(d.path).write_text(d.title)
    frame.top.components.append(component("spare-1", files["spare"], suppressed=True))
    Path(frame.top.path).write_text(f"{Path(frame.top.path).read_text()}{files['spare'].path}\n")
    Path(frame.plate.path).write_text(files["base"].path)  # it is derived from it
    drawing = _drawing(sw, frame.top, files["other"], own="EAR99", notes=["no marking"])
    Path(drawing.path).write_text(f"{frame.top.path}\n{files['other'].path}")
    monkeypatch.setattr(tools_release, "_add_revision_row", lambda *a: "added")
    sw.docs = [frame.top, frame.plate, frame.bolt, drawing, *files.values()]
    for d in (frame.top, frame.plate, frame.bolt):
        d.levels[""].Add3("ExportControl", 30, "EAR99", 1)
    frame.plate.levels |= {"Default": Properties(), "-002": Properties(ExportControl="CUI")}  # not in the assembly, but in the file
    out = frame.release(components="pack", drawing="d.slddrw")
    said = next(w for w in out["warnings"] if w.startswith("Native files"))
    assert "differ from EAR99: base.sldprt: ITAR, other.sldprt: ITAR, plate.sldprt: CUI and EAR99, spare.sldprt: ITAR;" in said
    assert any("'EAR99' is not shown on Sheet1" in w for w in out["warnings"])  # no pdf was asked for, but the drawing itself went out
    sw.start(audit_enabled=False, require_marking=True)
    with pytest.raises(SwError, match="'EAR99' is not shown on Sheet1"):
        frame.release("B", drawing="d.slddrw")
    drawing.notes = {"Sheet1": ["EAR99"]}
    sw.docs.remove(files["spare"])
    with pytest.raises(SwError, match="marking of spare.sldprt could not be read.*Open it with open_document, or take it out of the model"):
        frame.release("B", components="pack", drawing="d.slddrw")
    assert frame.release("B", components="ignore")["revision"] == "B"
    frame.bolt.levels[""].Delete2("ExportControl")
    frame.plate.levels[""].Delete2("ExportControl")  # its configuration -002 has one
    said = "Export blocked: The marking of spare.sldprt could not be read.* plate.sldprt \\(Default\\), bolt.sldprt would be issued without a 'ExportControl'"
    with pytest.raises(SwError, match=said):
        frame.release("C", components="pack")
    frame.top.levels |= {"DefaultSM-FLAT-PATTERN": Properties()}  # goes by the configuration it belongs to
    assert frame.release("C", components="ignore")["revision"] == "C"
    frame.top.levels[""].Delete2("ExportControl")
    with pytest.raises(SwError, match="no 'ExportControl'"):
        tools_release.release("D", "x", "QA", exports=[])


def test_a_dry_run_lists_every_problem_of_the_exports(frame, sw):
    sw.start(audit_enabled=False, require_marking=True)
    ask = lambda **kw: tools_release.release("A", "x", "QA", exports=["flat_dxf", "pdf", "step", "x_t"], dry_run=True, **kw)["problems"]
    assert [p[:40] for p in ask()] == ["A flat_dxf export needs a sheet metal pa", "pdf and dxf are made from the drawing; g", "Export blocked: the document has no 'Exp"]
    drawing = _drawing(sw, frame.top, own="EAR99", notes=["no marking"])
    Path(drawing.path).write_text("")
    sw.docs.append(drawing)
    assert len(said := ask(drawing="d.slddrw")) == 3 and "'EAR99' is not shown on Sheet1" in said[2]


def test_a_dry_run_lists_everything_and_touches_nothing(frame, sw, monkeypatch):
    rebuilt = []
    monkeypatch.setattr(tools_release, "_rebuild_errors", lambda d, rebuild=True: [rebuilt.append(rebuild), "Fillet1"][1:])
    sw.start(audit_enabled=False, require_marking=True, read_only=True)
    frame.issued(frame.top, "B", "TOP-1")
    frame.top.read_only = True
    before = {p: p.stat().st_mtime_ns for p in sw.ws.rglob("*")}
    out = frame.release("A", components="check", dry_run=True)
    assert out["ready"] is False and out["previous"] is None and len(out["problems"]) == 5
    for said, what in zip(out["problems"], ("read-only", "does not come after", "no 'ExportControl'", "Not every component", "rebuild errors in Fillet1")):
        assert what in said
    assert {p: p.stat().st_mtime_ns for p in sw.ws.rglob("*")} == before and rebuilt == [False] and frame.top.saves == 0 and sw.activated == []
    monkeypatch.setattr(tools_release, "_rebuild_errors", lambda d, rebuild=True: [])
    sw.start(audit_enabled=False)
    frame.top.read_only = False
    ready = {"ready": True, "problems": [], "part_no": "TOP-1", "configuration": "Default", "revision": "C", "previous": "B"}
    assert frame.release("C", dry_run=True) == ready
    tried = []
    monkeypatch.setattr(tools_release, "_export_step", lambda doc, ext, p, ap: tried.append((ap, p)))
    frame.top.NeedsRebuild2 = 1
    assert "top.sldasm needs a rebuild" in frame.release("C", dry_run=True)["warnings"][0]
    frame.top.NeedsRebuild2 = 0
    assert frame.release("C", dry_run=True, step_ap="242") == ready and tried[0][0] == "242" and not tried[0][1].parent.exists()
    assert not (sw.ws / "releases" / "TOP-1").exists()


@pytest.fixture
def shop(sw, monkeypatch):
    """A part and its drawing, ready to release, with exports that write small files."""
    part, drawing = Doc(sw.ws / "brk.sldprt", PartNo="BRK-1", Revision=(3, "7")), Doc(sw.ws / "brk.slddrw", 3)
    drawing.views = [("Sheet1", part, "Default")]
    part.levels["Default"] = Properties(Revision="7")
    for d in (part, drawing):
        Path(d.path).write_text("native")
    sw.docs = [drawing, part]
    shop = types.SimpleNamespace(part=part, drawing=drawing, rows=[], fail=None, says={}, exported=[], made=[], releases=sw.ws / "releases")

    def row(doc, rev, *_, undo):
        undo.append(("the row", shop.rows.pop))
        shop.rows.append(rev)
        return "added"

    def export(path, step_ap="auto", mesh=None):
        kind = Path(path).suffix
        if shop.fail == kind:
            raise SwError("Export blocked: no licence.")
        shop.exported.append((kind, part.active, mesh))
        shop.made.append((Path(path).name, sw.activated[-1].title))  # an export is made of the active document
        Path(path).write_text("issued")
        return {"file": path, **shop.says.get(kind, {})}

    shop.add_row = tools_release._add_revision_row
    monkeypatch.setattr(tools_release, "_add_revision_row", lambda *a: row(*a[:5], undo=a[5]))
    monkeypatch.setattr(tools_release, "_rebuild_errors", lambda d, rebuild=True: [])
    monkeypatch.setattr(tools_release, "export", export)
    monkeypatch.setattr(tools_release, "export_marking", lambda *a: ("", []))
    shop.release = lambda rev, **kw: tools_release.release(rev, "CHANGED", "QA", **kw)
    return shop


def test_a_failed_release_is_taken_back_and_can_be_repeated(shop):
    before = Path(shop.part.path).read_text()
    shop.fail = ".pdf"  # the second export, after the documents were stamped
    with pytest.raises(SwError, match="Export blocked: no licence. Nothing was released. The revision stamp was taken back. .* so they are as they were. If SolidWorks "
                                      "now shows unsaved changes of brk.sldprt and brk.slddrw, that is the rebuild and the stamp"):
        shop.release("A")
    assert shop.rows == [] and not (shop.releases / "BRK-1").exists() and not (shop.releases / "release_log.csv").exists()
    assert shop.part.levels[""].rows == {"PartNo": (30, "BRK-1"), "Revision": (3, "7")} and shop.drawing.levels[""].rows == {}
    assert shop.part.levels["Default"].rows == {"Revision": (30, "7")}
    assert shop.part.saves == shop.drawing.saves == 0 and Path(shop.part.path).read_text() == before  # still the file that was released last
    shop.fail = None
    done = shop.release("A")
    assert shop.rows == ["A"] and done["history"] == ["A"] and done["previous"] is None
    assert shop.part.levels["Default"].rows["Revision"] == (30, "A")  # $PRPSHEET reads the configuration's before the file's


def test_a_failed_save_stops_the_release(shop):
    shop.drawing.save_result = (False, 2, 0)
    with pytest.raises(SwError, match="Could not save .*brk.slddrw: swReadOnlySaveError") as e:
        shop.release("A")
    assert "Nothing was released" in str(e.value) and shop.rows == [] and not (shop.releases / "BRK-1").exists()
    assert shop.part.saves == 2 and "brk.sldprt had been saved with the stamp and saved again without it" in str(e.value)


def test_a_release_cleans_up_when_solidworks_is_gone(sw, shop, monkeypatch):
    def crash(*a, **kw):
        """From now on every call into the documents fails, and SolidWorks would be started anew by asking for one."""
        def gone(*a, **kw):
            raise pywintypes.com_error(-2147023174, "The RPC server is unavailable.", None, None)

        sw.alive = False
        for d in (shop.part, shop.drawing):
            for n in ("GetPathName", "GetTitle", "Save3", "ForceRebuild3", "GetType", "CustomPropertyManager", "ShowConfiguration2"):
                monkeypatch.setattr(d, n, gone, raising=False)
        gone()

    export = tools_release.export
    with monkeypatch.context() as m:
        m.setattr(tools_release, "export", lambda path, **kw: crash() if path.endswith(".pdf") else export(path, **kw))
        with pytest.raises(SwError, match="closed or crashed.* Nothing was released. The files of the documents had not been saved yet, so they are as they were.$"):
            shop.release("A")
    assert not (shop.releases / "BRK-1").exists() and shop.part.saves == 0


def test_a_crash_after_the_first_save_names_what_stays(sw, shop, monkeypatch):
    def crash(*a, **kw):
        sw.alive = False
        raise pywintypes.com_error(-2147023174, "The RPC server is unavailable.", None, None)

    monkeypatch.setattr(shop.drawing, "Save3", crash, raising=False)
    with pytest.raises(SwError, match="Nothing was released. This could not be taken back: brk.sldprt as it was saved with the stamp. A release of the same revision"):
        shop.release("A")
    assert not (shop.releases / "BRK-1").exists() and shop.part.saves == 1


def test_a_property_that_is_refused_is_the_error_that_is_told(shop):
    shop.part.levels["Default"] = Properties()
    shop.part.levels[""] = Properties(PartNo="BRK-1")
    add = shop.part.levels[""].Add3
    shop.part.levels[""].Add3 = lambda name, *a: 1 if name == "ApprovedBy" else add(name, *a)
    with pytest.raises(SwError, match="did not take 'QA' for the property ApprovedBy .*The revision stamp was taken back"):
        shop.release("A")
    assert shop.part.levels[""].rows == {"PartNo": (30, "BRK-1")}
    shop.part.levels[""].Delete2 = lambda name: 2  # and now they stay
    with pytest.raises(SwError, match="did not take 'QA'.*could not be taken back: the stamp of brk.sldprt"):
        shop.release("A")


def test_what_the_exports_say_is_passed_on(shop):
    shop.says = {".step": {"step_protocol": "AP214", "solids": 1, "note": "AP242 not available (licence); exported AP214"}}
    done = shop.release("A", exports=["step", "stl"])
    assert done["warnings"] == ["BRK-1_A.step: AP242 not available (licence); exported AP214"]
    step = next(f for f in done["files"] if f["file"].endswith(".step"))
    assert (step["step_protocol"], step["solids"]) == ("AP214", 1)
    assert json.loads((Path(done["folder"]) / "manifest.json").read_text(encoding="utf-8"))["files"][2]["step_protocol"] == "AP214"
    assert shop.exported[-1] == (".stl", "Default", {"keep_position": True})  # on the origin of the model, whatever the user's option is


@pytest.fixture
def family(sw, shop):
    """A part with two dash numbers, -001 active, and a drawing of each."""
    p = shop.part
    p.levels = {"": Properties(Revision="-"), "-001": Properties(PartNo="BRK-1-001"), "-002": Properties(PartNo="BRK-1-002")}
    p.active, shop.drawing.views = "-001", [("Sheet1", p, "-002SM-FLAT-PATTERN"), ("Sheet1", p, "-002")]
    shop.first = Doc(sw.ws / "brk-001.slddrw", 3)
    shop.first.views = [("Sheet1", p, "-001")]
    Path(shop.first.path).write_text("native")
    return shop


def test_the_files_are_those_of_the_configuration_on_the_drawing(sw, family):
    out = family.release("A", dry_run=True)
    assert out["ready"] and (out["part_no"], out["configuration"]) == ("BRK-1-002", "-002") and family.part.active == "-001"
    done = family.release("A", exports=["step", "pdf"])
    assert done["configuration"] == "-002" and [e[:2] for e in family.exported] == [(".step", "-002"), (".pdf", "-002")]
    assert family.made == [("BRK-1-002_A.step", "brk.sldprt"), ("BRK-1-002_A.pdf", "brk.slddrw")]
    assert family.part.active == "-001" and json.loads((Path(done["folder"]) / "manifest.json").read_text(encoding="utf-8"))["configuration"] == "-002"
    family.fail = ".step"
    with pytest.raises(SwError, match="no licence"):
        family.release("B")
    assert family.part.active == "-001"
    # a drawing of several configurations goes with the active one, which has to be among them
    family.part.levels["-003"] = Properties()
    family.drawing.views = [("Sheet1", family.part, c) for c in ("-002", "-003")]
    with pytest.raises(SwError, match="brk.slddrw shows the configurations -002, -003 of brk.sldprt, but -001 is active. Activate"):
        family.release("B")
    assert "-001 is active" in family.release("B", dry_run=True)["problems"][0]
    family.part.active = "-003"
    assert family.release("B", dry_run=True)["configuration"] == "-003"


def test_the_stamp_does_not_change_which_configuration_goes_out(sw, family):
    """A drawing that shows two configurations with one part number: both are stamped, and to look at the second can leave it active."""
    p = family.part
    p.levels["-002-ALT"], p.active = Properties(PartNo="BRK-1-002", Revision="-"), "-002"
    family.drawing.views = [("Sheet1", p, c) for c in ("-002", "-002-ALT")]
    _wanders(p, "-002-ALT")
    assert family.release("A", exports=["step", "pdf", "stl"])["configuration"] == "-002"
    assert [e[:2] for e in family.exported] == [(".step", "-002"), (".pdf", "-002"), (".stl", "-002")] and p.active == "-002"
    assert p.levels["-002-ALT"].rows["Revision"] == (30, "A")


class RevisionTable:
    """A revision block without a column for who approved: a title, the headers and the revisions."""
    Anchored, AnchorType, ColumnCount = False, 2, 3

    def __init__(self):
        self.cells, self.ids, self.upwards = [["REVISIONS", "", ""], ["REV", "DESCRIPTION", "DATE"]], [0, 0], False

    RowCount = property(lambda self: len(self.cells))
    kinds = [0] * 5  # the types of the columns; a template can leave them out
    GetColumnType = lambda self, c: self.kinds[c]  # noqa: E731
    GetColumnTitle = lambda self, c: self.cells[-2 if self.upwards else 1][c]  # noqa: E731
    Text2 = lambda self, r, c, shown: self.cells[r][c]  # noqa: E731
    GetColumnWidth, GetRowHeight = lambda self, c: 0.05, lambda self, r: 0.01
    GetAnnotation = lambda self: types.SimpleNamespace(GetPosition=lambda: (0.4, 0.28, 0))  # noqa: E731

    def SetText(self, r, c, v):
        self.cells[r][c] = v

    def AddRevision(self, rev):
        """The ids count up, and with the headers at the bottom the block grows upwards."""
        at, new = 0 if self.upwards else len(self.cells), max(self.ids) + 1
        self.cells.insert(at, [rev, "", "12/24/2026", "", ""][:self.ColumnCount])
        self.ids.insert(at, new)
        return new

    CurrentRevision = property(lambda self: " ABCDEFGH"[len(self.cells) - 2].strip())  # by the number of rows, whatever they say
    GetIdForRowNumber = lambda self, r: self.ids[r]  # noqa: E731
    GetRowNumberForId = lambda self, i: self.ids.index(i)  # noqa: E731
    GetRevisionForId = lambda self, i: self.cells[self.ids.index(i)][0]  # noqa: E731


def test_what_the_revision_block_does_not_show_is_told(sw, shop, monkeypatch):
    monkeypatch.setattr(tools_drawing, "SW", sw)
    vars(sw.C).update({f"swRevisionTableColumnType_{n}": i for i, n in enumerate(("Zone", "Revision", "Description", "Date", "Approved"), 1)})
    monkeypatch.setattr(tools_release, "_add_revision_row", shop.add_row)
    d = shop.drawing
    looked = []
    monkeypatch.setattr(tools_drawing, "_view_things", lambda drw: (looked.append(drw.sheet), [("Drawing View1", (0.25, 0.10, 0.35, 0.255)), ("Drawing View2", (0, 0, 0.1, 0.1))])[1])
    monkeypatch.setattr(tools_drawing, "_fixed_things", lambda drw, table: [])
    table = RevisionTable()
    d.sheets, d.revision_tables = ["Sheet1", "Sheet2"], {"Sheet2": table}
    lost = "The revision block of brk.slddrw has no column for approved, so that is not shown."
    dry = shop.release("A", dry_run=True)
    assert dry["ready"] and dry["warnings"] == [lost] and looked == [] and table.RowCount == 2
    # 150 x 20 mm hung up at (400, 280) reaches down to 260 mm; with a row more to 250 mm, over the view
    done = shop.release("A")
    assert table.cells[2] == ["A", "CHANGED", done["date"]] and looked == ["Sheet2"] and d.sheet == "Sheet1"
    assert done["warnings"] == [lost, "With the new row the revision block of brk.slddrw overlaps Drawing View1; move the view with edit_view."]
    monkeypatch.setattr(tools_drawing, "_view_things", lambda drw: 1 / 0)
    assert "could not be checked; look at the drawing" in shop.release("B")["warnings"][1] and d.sheet == "Sheet1"


@pytest.mark.parametrize("columns, named", [
    ({"REV": 0, "DESCRIPTION": 0, "DATE": 0}, {"rev": 0, "description": 1, "date": 2}),  # a template can leave the types out
    ({"": 0, "DATE OF ISSUE": 0}, {}),
    ({"REV.": 302, "ECO": 303, "DESCRIPTION": 303, "DATE": 304, "STATUS": 303, "APPROVED": 305}, {"rev": 0, "description": 2, "date": 3, "approved": 5}),  # as SolidWorks types what is inserted
    ({"REV.": 302, "DESCRIPTION": 303, "DATE": 304, "CHECKED": 305, "APPROVED": 303}, {"rev": 0, "description": 1, "date": 2, "approved": 4}),  # the title was written over, and the column inserted
    ({"REV.": 302, "DATE": 303, "BESCHREIBUNG": 303, "Date": 304, "GENEHMIGT": 305}, {"rev": 0, "date": 3, "description": 2, "approved": 4}),
    # titles of the company's own, of which the types tell nothing
    ({"REV": 302, "ECO NO.": 303, "DESCRIPTION OF CHANGE": 303, "DATE": 304, "APPROVED": 305}, {"rev": 0, "description": 2, "date": 3, "approved": 4}),
    ({"REV.": 302, "ÄNDERUNGS-NR.": 303, "BESCHREIBUNG": 303, "DATUM": 304, "GENEHMIGT": 305}, {"rev": 0, "description": 2, "date": 3, "approved": 4}),
    ({"REV": 302, "DESCRIPTION": 303, "DATE": 304, "CHECKED": 305, "APPROVED BY": 303}, {"rev": 0, "description": 1, "date": 2, "approved": 4}),
    ({"REV": 302, "TEXT": 303, "APPROVAL DATE": 303, "DATE": 304, "SIGNATURE": 305}, {"rev": 0, "description": 1, "date": 3, "approved": 4}),
    ({"REV": 302, "ECO NO.": 303, "DATE": 304, "APPROVED": 305}, {"rev": 0, "date": 2, "approved": 3}),  # one without a description
    ({"REV": 302, "CHANGE": 303, "REASON": 303, "DATE": 304, "APPROVED": 305}, {"rev": 0, "date": 3, "approved": 4}),  # either of two
    ({"REV": 302, "ÄNDERUNG": 303, "DATUM": 304, "NAME": 305}, {"rev": 0, "description": 1, "date": 2, "approved": 3}),
    ({"REV": 302, "ECO #": 303, "DATE APPROVED": 304, "APPROVED BY": 305}, {"rev": 0, "date": 2, "approved": 3}),
    ({"REV": 302, "DESCRIPTION / ECO NO.": 303, "APPROVED / DATE": 305}, {"rev": 0, "description": 1, "approved": 2})])  # two in one
def test_the_columns_of_a_revision_block(sw, monkeypatch, columns, named):
    monkeypatch.setattr(tools_drawing, "SW", sw)
    vars(sw.C).update({f"swRevisionTableColumnType_{n}": 301 + i for i, n in enumerate(("Zone", "Revision", "Description", "Date", "Approved"))})
    table = RevisionTable()
    table.ColumnCount, table.kinds, table.cells = len(columns), list(columns.values()), [["REVISIONS", "", "", "", "", ""], list(columns)]
    assert tools_drawing._revision_columns(table) == named


@pytest.mark.parametrize("typed", [True, False])
@pytest.mark.parametrize("upwards, own", [(False, True), (True, True), (False, False)])  # the titles at the bottom; a block without an APPROVED column
def test_who_approved_does_not_go_under_status(sw, shop, monkeypatch, typed, upwards, own):
    """A revision that reads APPROVED in a column of the company's own does not make that the one for who approved."""
    monkeypatch.setattr(tools_drawing, "SW", sw)
    vars(sw.C).update({f"swRevisionTableColumnType_{n}": 301 + i for i, n in enumerate(("Zone", "Revision", "Description", "Date", "Approved"))})
    monkeypatch.setattr(tools_release, "_add_revision_row", shop.add_row)
    monkeypatch.setattr(tools_drawing, "_view_things", lambda drw: [])
    monkeypatch.setattr(tools_drawing, "_fixed_things", lambda drw, table: [])
    table, n = RevisionTable(), 5 if own else 4
    table.ColumnCount, table.upwards, table.kinds = n, upwards, [302, 303, 304, 0, 305] if typed else [0] * 5
    rows = [["REVISIONS", "", "", "", ""], ["REV", "DESCRIPTION", "DATE", "STATUS", "APPROVED"], ["A", "FIRST", "1/1/2026", "APPROVED", "QA"], ["B", "DATE", "1/2/2026", "APPROVED", "QA"]]
    table.cells, table.ids = [r[:n] for r in rows], [0, 0, 1, 2]
    if upwards:
        table.cells, table.ids = table.cells[::-1], table.ids[::-1]
    shop.drawing.revision_tables = {"Sheet1": table}
    done = shop.release("C")
    assert table.cells[table.ids.index(3)] == ["C", "CHANGED", done["date"], "", "QA"][:n]
    assert done.get("warnings") == (None if own else ["The revision block of brk.slddrw has no column for approved, so that is not shown."])


def test_a_column_that_could_be_another_one_is_left_empty(sw, shop, monkeypatch):
    monkeypatch.setattr(tools_drawing, "SW", sw)
    vars(sw.C).update({f"swRevisionTableColumnType_{n}": 301 + i for i, n in enumerate(("Zone", "Revision", "Description", "Date", "Approved"))})
    monkeypatch.setattr(tools_release, "_add_revision_row", shop.add_row)
    monkeypatch.setattr(tools_drawing, "_view_things", lambda drw: [])
    monkeypatch.setattr(tools_drawing, "_fixed_things", lambda drw, table: [])
    table = RevisionTable()
    table.ColumnCount, table.kinds, table.cells = 5, [302, 303, 304, 303, 305], [["REVISIONS", "", "", "", ""], ["REV", "CHANGE", "DATUM", "REASON", "NAME"]]
    shop.drawing.revision_tables = {"Sheet1": table}
    done = shop.release("A")
    assert table.cells[2] == ["A", "", done["date"], "", "QA"]
    assert len(done["warnings"]) == 1 and "several columns that could be the one for description (CHANGE, REASON), so none is filled in. In SolidWorks, write description into its row, or give that column the title DESCRIPTION." in done["warnings"][0]
    table.cells[1][3] = "BESCHREIBUNG"
    assert "warnings" not in shop.release("B") and table.cells[3][1:4:2] == ["", "CHANGED"]


def test_what_is_shown_flat_is_not_released(family):
    _flatten(family.part, "-002")
    assert "The part is shown flat (Flat-Pattern1)" in family.release("A", dry_run=True)["problems"][0]
    with pytest.raises(SwError, match="shown flat .*Fold it with flat_pattern"):
        family.release("A")
    assert family.exported == [] and family.part.levels["-002"].rows == {"PartNo": (30, "BRK-1-002")}  # before the stamp
    _flatten(family.part, "-001", "-002SM-FLAT-PATTERN")  # not the one that goes out, though it is active; and the drawing's own flat view
    assert family.release("A")["revision"] == "A"


def test_an_assembly_with_a_flat_part_is_not_released(frame):
    _flatten(frame.plate, "Default")
    frame.top.components[0].ReferencedConfiguration = "Default"
    for how in ("ignore", "pack"):
        assert "plate.sldprt (shown flat: Flat-Pattern1)" in frame.release(components=how, dry_run=True)["problems"][0]
        with pytest.raises(SwError, match="not in its finished shape: plate.sldprt"):
            frame.release(components=how)
    frame.top.components[0].ReferencedConfiguration = "DefaultSM-FLAT-PATTERN"
    assert frame.release()["revision"] == "A"


def test_a_release_lies_on_the_models_origin(sw, shop, monkeypatch):
    monkeypatch.setattr(tools_doc.g, "feature_by_name", lambda doc, n: types.SimpleNamespace(Name=n, GetTypeName2=lambda: "CoordSys") if n == "CS1" else None)
    sw.templates[134], sw.app.SetUserPreferenceStringValue, export, frames = "CS1", sw.templates.__setitem__, tools_release.export, []

    def recorded(path, **kw):
        frames.append(tools_doc._users_frame(shop.part))
        return export(path, **kw)

    monkeypatch.setattr(tools_release, "export", recorded)
    assert "warnings" not in shop.release("A", exports=["step", "x_t", "stl"])
    assert frames == [None] * 3 and sw.templates[134] == "CS1"  # the user's own again
    shop.fail = ".step"
    with pytest.raises(SwError, match="no licence"):
        shop.release("B")
    assert sw.templates[134] == "CS1"
    shop.fail = None
    sw.app.SetUserPreferenceStringValue = lambda option, v: sw.templates.update({option: v or "CS1"})  # an empty one is not the default
    assert shop.release("B", exports=["step"])["revision"] == "B" and frames[-1] is None and sw.templates[134] == "CS1"
    sw.app.SetUserPreferenceStringValue = lambda option, v: None
    with pytest.raises(SwError, match="SolidWorks keeps CS1 as the output coordinate system.*Nothing was released. The revision stamp was taken back"):
        shop.release("C", exports=["step"])
    assert len(frames) == 5


def test_dash_numbers_are_released_one_by_one(sw, family):
    assert family.release("A", exports=["step"])["part_no"] == "BRK-1-002"
    levels = lambda: {c: p.rows.get("Revision", (0, None))[1] for c, p in family.part.levels.items() if c in ("-001", "-002")}
    assert levels() == {"-001": None, "-002": "A"} and family.part.levels[""].rows["Revision"][1] == "-"  # it would show on the other one
    sw.docs = [family.first, family.part]
    done = family.release("A", exports=["step"])
    assert done["part_no"] == "BRK-1-001" and done["previous"] is None and levels() == {"-001": "A", "-002": "A"}
    status = lambda *a, **kw: tools_release.release_status(*a, **kw)
    sw.docs = [family.part, family.first]
    assert {k: v for k, v in status()["active"].items() if k != "document"} == {"state": "as released", "part_no": "BRK-1-001", "revision": "A"}
    assert status(revision="A")["releases"][0]["part_no"] == "BRK-1-001"
    family.part.active = "-002"  # the file has been saved since, for the other one
    assert {k: v for k, v in status()["active"].items() if k != "document"} == {
        "state": "changed since its release", "part_no": "BRK-1-002", "revision": "A", "file_released_as": "BRK-1-001 A"}
    # an assembly of both can be released, and is told what the checksum does not show
    top = Doc(sw.ws / "top.sldasm", 2, PartNo="TOP-1")
    Path(top.path).write_text("")
    top.components = [component("brk-1", family.part, "-001"), component("brk-2", family.part, "-002"), component("brk-3", family.part, "-002")]
    sw.docs = [top, family.part]
    done = family.release("A", exports=["step"], components="check")
    assert done["components"] == {"brk.sldprt (-001)": "BRK-1-001 A", "brk.sldprt (-002)": "changed since BRK-1-002 A (the file was released as BRK-1-001 A)"}
    assert done["warnings"] == [w for w in done["warnings"] if "released again as BRK-1-001 A after BRK-1-002 A" in w] and len(done["warnings"]) == 1
    family.part.levels["-002"].rows["PartNo"] = (30, "BRK-1-009")
    with pytest.raises(SwError, match=r"brk.sldprt \(BRK-1-009\) is not released"):
        family.release("B", exports=["step"], components="check")


def test_a_number_of_its_own_starts_a_history(sw, family):
    numbers = {c: family.part.levels[c].rows.pop("PartNo") for c in ("-001", "-002")}
    assert family.release("A", exports=["step"])["part_no"] == "brk"
    for c, n in numbers.items():
        family.part.levels[c].rows["PartNo"] = n
    out = family.release("A", dry_run=True)
    assert out["ready"] and "brk.sldprt has been released as brk (A). BRK-1-002, the number of the configuration" in out["warnings"][0]


def test_read_only_documents_are_refused_before_the_stamp(shop):
    Path(shop.part.path).chmod(stat.S_IREAD)
    with pytest.raises(SwError, match="brk.sldprt is read-only"):
        shop.release("A")
    Path(shop.part.path).chmod(stat.S_IWRITE)
    shop.drawing.read_only = True
    with pytest.raises(SwError, match="brk.slddrw is read-only"):
        shop.release("A")
    assert shop.part.saves == shop.drawing.saves == 0 and "ReleaseDate" not in shop.part.levels[""].rows


def test_issued_files_stay_as_they_were_issued(shop):
    done = shop.release("P1")
    folder = Path(done["folder"])
    for f in folder.iterdir():
        with pytest.raises(PermissionError):
            f.write_text("changed")
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["part_no"] == "BRK-1" and manifest["audit"] is None and len(manifest["files"]) == 4  # no audit log here
    with pytest.raises(SwError, match="does not come after"):
        shop.release("A")
    done = shop.release("A", after="P1")
    assert done["history"] == ["P1", "A"]
    log = tools_release._history(shop.releases / "release_log.csv", "BRK-1")
    assert log[-1]["description"] == "CHANGED [new revision scheme after P1]" and log[0]["description"] == "CHANGED"


def test_a_log_saved_in_another_form_is_not_an_empty_one(sw, shop, capsys):
    for r in "AB":
        shop.release(r)
    log = shop.releases / "release_log.csv"
    good = log.read_text(encoding="utf-8")
    lines = [x for x in good.splitlines() if x]
    quoted = ['"' + x.replace('"', '""') + '"' for x in lines]
    for text, why in (("\n".join(quoted), "line 1 does not name the columns part_no, revision"), ("\n".join([lines[0], *quoted[1:]]), "line 2 does not have the 7 cells"),
                      ("\n".join(lines).replace(",", ";"), "line 1 does not name"), ("\n".join([*lines, "BRK-1,C,2026-12-24,HOLE, WIDER,QA,f,0"]), "line 12 does not have")):
        log.write_text(text, encoding="utf-8-sig")
        assert why in shop.release("A1", dry_run=True)["problems"][0]
        for ask in (lambda: shop.release("A1"), tools_release.release_status, lambda: tools_release.release_status("BRK-1")):
            with pytest.raises(SwError, match=f"release_log.csv cannot be used: {why}.*Put back a copy"):
                ask()
        assert cli.main(["verify-release", "--workspace", str(sw.ws)]) == 2 and why in capsys.readouterr().out
    log.write_bytes(good.replace("CHANGED", "Ø6").encode("cp1252"))
    with pytest.raises(SwError, match="not saved as UTF-8"):
        shop.release("C")
    log.write_text("\n".join([*lines, ",,,,,,"]), encoding="utf-8-sig")  # an empty line of a spreadsheet is no damage
    assert shop.release("C", dry_run=True)["previous"] == "B"


def test_releases_that_the_log_has_lost_are_not_forgotten(sw, shop, capsys):
    for r in "AB":
        shop.release(r)
    log = shop.releases / "release_log.csv"
    whole = log.read_text(encoding="utf-8")
    log.unlink()
    with pytest.raises(SwError, match="does not list BRK-1/A, BRK-1/B, which look like releases of BRK-1.*Put back the log"):
        shop.release("A2")
    assert shop.part.saves == 2 and cli.main(["verify-release", "--workspace", str(sw.ws)]) == 2 and "does not list them: BRK-1/A, BRK-1/B" in capsys.readouterr().out
    (shop.releases / "BRK-1" / "A").rename(sw.ws / "elsewhere")
    with pytest.raises(SwError, match="already holds an issued release of BRK-1"):
        shop.release("B")
    log.write_text(whole, encoding="utf-8")
    assert shop.release("C", dry_run=True)["ready"] and len(shop.release("B", dry_run=True)["problems"]) == 1  # released already, and nothing else


def test_what_an_interrupted_release_left_is_not_taken_over(shop):
    left = shop.releases / "BRK-1" / "A"
    (left / "assembly_files").mkdir(parents=True)
    (left / "BRK-1_A.dxf").write_text("old try")
    with pytest.raises(SwError, match="A is not empty, although BRK-1 A is not released: it holds assembly_files, BRK-1_A.dxf, probably from"):
        shop.release("A")
    assert "is not empty" in shop.release("A", dry_run=True)["problems"][0] and "ReleaseDate" not in shop.part.levels[""].rows
    (left / "assembly_files").rmdir()
    (left / "BRK-1_A.dxf").rename(left / "Thumbs.db")
    assert shop.release("A")["history"] == ["A"] and tools_release.release_status("BRK-1")["ok"]


def test_an_edited_manifest_is_noticed(sw, shop, capsys):
    folder = Path(shop.release("A")["folder"])
    manifest, log = folder / "manifest.json", shop.releases / "release_log.csv"
    good, rows = manifest.read_text(encoding="utf-8"), log.read_text(encoding="utf-8")
    manifest.chmod(stat.S_IWRITE)
    check = lambda: (lambda r: (r["ok"], r["files"]["manifest.json"], r.get("log_differs")))(tools_release.release_status("BRK-1")["releases"][0])
    assert check() == (True, "ok", None)
    old = "".join(x for x in rows.splitlines(True) if "manifest.json" not in x)  # a log from before the manifest was in it
    for k, v in (("approved_by", "SOMEBODY"), ("description", "other"), ("revision", "Z"), ("components", [{"file": "x"}])):
        manifest.write_text(json.dumps(json.loads(good) | {k: v}), encoding="utf-8")
        log.write_text(rows, encoding="utf-8")
        assert check() == (False, "changed", None)
        log.write_text(old, encoding="utf-8")
        assert check() == ((False, "changed", None) if k != "components" else (True, "ok", None))
    manifest.write_text(good, encoding="utf-8")
    log.write_text(rows.replace(",QA,", ",QB,"), encoding="utf-8")
    assert check() == (False, "ok", ["approved_by"])
    assert cli.main(["verify-release", "--workspace", str(sw.ws)]) == 1 and "the log's approved_by is not the manifest's" in capsys.readouterr().out
    today = json.loads(good)["date"]
    log.write_text(rows.replace(f",{today},", ",24/12/2026,"), encoding="utf-8")  # as Excel writes a date
    assert check() == (True, "ok", None)


def test_a_drawing_of_several_models_keeps_its_release(sw, shop):
    nut = Doc(sw.ws / "nut.sldprt")
    Path(nut.path).write_text("nut")
    shop.drawing.views.append(("Sheet1", nut, ""))
    sw.docs = [shop.part, shop.drawing, nut]
    shop.release("A", drawing="brk.slddrw")
    sw.docs = [shop.drawing, shop.part, nut]
    active = lambda: {k: v for k, v in tools_release.release_status()["active"].items() if k != "document"}
    assert active() == {"state": "as released", "part_no": "BRK-1", "revision": "A"}
    Path(shop.drawing.path).write_text("another view")
    assert active() == {"state": "changed since its release", "part_no": "BRK-1", "revision": "A"}
    assert tools_release.release_status(revision="A")["releases"][0]["part_no"] == "BRK-1"
    Path(shop.drawing.path).unlink()
    assert active() == {"state": "its file is missing", "part_no": "brk"}
    sw.docs = [shop.part]
    Path(shop.part.path).unlink()
    with pytest.raises(SwError, match="brk.sldprt is not there any more.*save_document path="):
        shop.release("B", exports=["step"])


def test_the_manifest_holds_the_head_of_the_audit_log(sw, shop):
    a = sw.start()
    a.audit.record("extrude", {"depth": 5}, True)
    head = json.loads((Path(shop.release("A")["folder"]) / "manifest.json").read_text(encoding="utf-8"))["audit"]
    assert head == a.audit.head() and head["seq"] == 1


def test_a_release_is_checked_against_its_checksums(sw, shop, capsys):
    shop.release("A")
    folder = Path(shop.release("B")["folder"])
    status = tools_release.release_status
    out = status()
    assert out["parts"][0] | {"date": 0} == {"part_no": "BRK-1", "revision": "B", "date": 0, "approved_by": "QA", "description": "CHANGED", "revisions": ["A", "B"]}
    sw.docs = [shop.part, shop.drawing]  # the part is active
    assert status()["active"] == {"document": shop.part.path, "state": "as released", "part_no": "BRK-1", "revision": "B"}
    Path(shop.part.path).write_text("worked on")
    assert status()["active"]["state"] == "changed since its release" and status()["active"]["revision"] == "B"
    both = status("brk-1")
    assert both["ok"] and [r["files"] for r in both["releases"]] == [
        {n: "ok" for n in ("brk.sldprt", "brk.slddrw", f"BRK-1_{r}.step", f"BRK-1_{r}.pdf", "manifest.json")} for r in "AB"]
    cmd = lambda *a: (cli.main(["verify-release", *a, "--workspace", str(sw.ws)]), capsys.readouterr().out)
    assert cmd()[0] == 0 and "OK: BRK-1 A" in cmd()[1]

    step, pdf = folder / "BRK-1_B.step", folder / "BRK-1_B.pdf"
    for p in (step, pdf):
        p.chmod(stat.S_IWRITE)
    step.write_text("another hole")
    pdf.unlink()
    (folder / "BRK-1_B.dxf").write_text("put there")
    (folder / "~$brk.sldprt").write_text("SolidWorks has it open")
    bad = status(revision="b")  # of the active part
    assert not bad["ok"] and bad["releases"][0]["unlogged"] == ["BRK-1_B.dxf"]
    assert {n for n, s in bad["releases"][0]["files"].items() if s != "ok"} == {"BRK-1_B.step", "BRK-1_B.pdf"} and bad["releases"][0]["files"]["BRK-1_B.pdf"] == "missing"
    code, text = cmd("BRK-1", "--rev", "B")
    assert code == 1 and "CHANGED: BRK-1 B" in text and "BRK-1_B.step changed, BRK-1_B.pdf missing, BRK-1_B.dxf was not issued" in text
    assert cmd("BRK-1", "--rev", "A")[0] == 0 and cmd("BRK-1", "--rev", "C")[0] == 2 and cmd("other")[0] == 2 and cmd("--rev", "A")[0] == 2
    with pytest.raises(SwError, match="lists no release of other. Released parts: BRK-1"):
        status("other")


def test_a_release_taken_out_of_the_log_and_a_moved_workspace(sw, shop, tmp_path: Path, capsys):
    a, b = (Path(shop.release(r)["folder"]) for r in "AB")
    log = shop.releases / "release_log.csv"
    log.write_text(log.read_text(encoding="utf-8").replace("\n\n", "\n"), encoding="utf-8-sig")  # as Excel writes it
    moved = tmp_path / "archive" / "releases"
    shutil.copytree(shop.releases, moved)
    assert all(r["ok"] for r in tools_release.check_releases(moved)) and tools_release.unlisted_releases(moved) == []
    (moved / "BRK-1" / "A" / "brk.sldprt").chmod(stat.S_IWRITE)
    (moved / "BRK-1" / "A" / "brk.sldprt").write_text("x")
    assert [r["ok"] for r in tools_release.check_releases(moved)] == [False, True]  # the copy was looked at, not the original
    manifest = b / "manifest.json"
    manifest.chmod(stat.S_IWRITE)
    manifest.write_text(manifest.read_text(encoding="utf-8").replace("sha256\": \"", "sha256\": \"0"), encoding="utf-8")
    assert tools_release.check_releases(shop.releases, "BRK-1", "B")[0]["files"]["manifest.json"] == "changed"
    log.write_text("".join(x for x in log.read_text(encoding="utf-8-sig").splitlines(True) if ",B," not in x), encoding="utf-8")
    assert tools_release.release_status()["not_in_log"] == ["BRK-1/B"] and tools_release.release_status("*")["ok"] is False
    assert cli.main(["verify-release", "--workspace", str(sw.ws)]) == 1 and "NOT IN THE LOG: BRK-1/B" in capsys.readouterr().out
    assert a.exists()


def test_the_audit_log_is_compared_with_what_the_releases_noted(sw, shop, tmp_path: Path, capsys):
    audit = sw.start().audit
    verify = lambda *a: (cli.main(["verify-audit", *a, "--workspace", str(sw.ws)]), capsys.readouterr().out)
    audit.record("extrude", {}, True)
    shop.release("A")
    audit.record("release", {}, True)
    shop.release("B")
    assert verify()[0] == 0 and "of 2 release(s) are all in it" in verify()[1]
    lines = audit.path.read_text(encoding="utf-8").splitlines(True)
    audit.path.write_text(lines[0], encoding="utf-8")  # the chain is still whole
    code, text = verify()
    assert code == 1 and "manifest of BRK-1/B (record 2 of" in text and "BRK-1/A" not in text and "cut off" in text
    other = tmp_path / "other.jsonl"
    other.write_text("".join(lines), encoding="utf-8")
    code, text = verify(str(other))
    assert code == 0 and "were not compared" in text


# ------------------------------------------------------------------------------------------ read-only mode


def test_mixed_tools_say_when_they_change_something(sw, monkeypatch):
    from solidworks_mcp import server, tools_drawing  # noqa: F401 - registers every tool

    sw.start(audit_enabled=False, read_only=True)
    tools = {f.__name__: f for f, _ in registry.TOOLS}
    for name, args in (("open_document", {"path": "a.sldprt"}), ("custom_properties", {"set": {"a": "b"}}), ("equations", {"delete": [0]}),
                       ("configurations", {"action": "delete", "name": "x"}), ("document_settings", {"decimals": 0}),
                       ("sheets", {"action": "activate", "name": "x"}), ("annotation_views", {"action": "create"}), ("dimxpert", {"action": "clear"}),
                       ("view_dimensions", {"view": "v", "arrange": True}), ("screenshot", {"save_as": "x.png"}),
                       ("configuration_table", {"export_csv": "x.csv"}), ("configuration_table", {"rows": [{"config": "a"}]}),
                       ("cut_list", {}), ("save_document", {}), ("export", {"path": "x.step"}),
                       ("release", {"revision": "A", "description": "x", "approved_by": "QA"})):
        with pytest.raises(SwError, match="read-only mode"):
            tools[name](**args)
    # these get as far as looking for a document, or the file
    for name, args in (("open_document", {"path": "a.sldprt", "read_only": True}), ("activate_document", {"name": "a"})):
        with pytest.raises(SwError, match="does not exist|No open document"):
            tools[name](**args)
    sw.docs = [Doc(sw.ws / "a.sldprt", PartNo="BRK-1")]
    assert json.loads(tools["custom_properties"]())["properties"] == {"PartNo": "BRK-1"}
    asked = []
    monkeypatch.setattr(tools_drawing, "SW", sw)
    sw.docs[0].DimXpertManager = lambda configuration, create: asked.append(create)
    assert json.loads(tools["dimxpert"](action="list")) == {"features": 0, "annotations": []} and asked == [False]  # reading makes no scheme
