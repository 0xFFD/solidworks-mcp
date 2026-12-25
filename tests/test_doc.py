"""Documents, exports, markings and releases without SolidWorks: small stand-ins answer like its documents."""

import json
import stat
import types
from pathlib import Path

import pytest

from solidworks_mcp import registry, tools_doc, tools_release
from solidworks_mcp.config import Settings
from solidworks_mcp.errors import SwError

CONSTANTS = {
    "swSaveAsOptions_Silent": 1, "swSaveAsOptions_Copy": 2, "swUnitSystem": 1, "swUnitSystem_MMGS": 4, "swUnitSystem_IPS": 3,
    "swDefaultTemplatePart": 8, "swDefaultTemplateAssembly": 9, "swDefaultTemplateDrawing": 10,
    "swCustomInfoText": 30, "swCustomInfoDate": 64, "swNote": 6, "swComponentSuppressed": 0, "swCustomPropertyReplaceValue": 2, "swCustomPropertyDeleteAndAdd": 1, "swCustomInfoAddResult_AddedOrChanged": 0,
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
        self.saves, self.save_result, self.read_only = 0, (True, 0, 0), False
        self.components, self.views, self.notes, self.sheets = [], [], {}, ["Sheet1"]

    ConfigurationManager = property(lambda self: types.SimpleNamespace(ActiveConfiguration=types.SimpleNamespace(Name=self.active)))
    GetPathName = lambda self: self.path  # noqa: E731
    GetTitle = lambda self: self.title  # noqa: E731
    GetType = lambda self: self.kind  # noqa: E731
    GetNext = lambda self: None  # noqa: E731
    GetSaveFlag = lambda self: False  # noqa: E731
    IsOpenedReadOnly = lambda self: self.read_only  # noqa: E731
    GetConfigurationNames = lambda self: [c for c in self.levels if c] or ["Default"]  # noqa: E731
    CustomPropertyManager = lambda self, c: self.levels.setdefault(c, Properties())  # noqa: E731
    ForceRebuild3 = lambda self, top: True  # noqa: E731

    def Save3(self, *_):
        self.saves += 1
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
    GetCurrentSheet = lambda self: types.SimpleNamespace(GetName=lambda: self.sheets[0])  # noqa: E731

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
    return types.SimpleNamespace(Name2=name, GetModelDoc2=lambda: doc, GetPathName=lambda: doc.path if doc else path,
                                 ReferencedConfiguration=configuration, GetSuppression2=lambda: 0 if suppressed else 2)


class FakeSW:
    def __init__(self):
        self.C = types.SimpleNamespace(**CONSTANTS)
        self.docs, self.activated, self.templates = [], [], {}
        self.app = types.SimpleNamespace(GetFirstDocument=self._first, GetDocuments=lambda: self.docs,
                                         GetUserPreferenceStringValue=lambda k: self.templates.get(k, ""),
                                         GetOpenDocumentByName=lambda p: next((d for d in self.docs if d.path.lower() == p.lower()), None))

    def _first(self):
        for d, following in zip(self.docs, [*self.docs[1:], None]):
            d.GetNext = lambda following=following: following
        return self.docs[0] if self.docs else None

    cast = staticmethod(lambda obj, iface: obj)
    cast_all = staticmethod(lambda objs, iface: list(objs or []))
    drawing = assembly = part = staticmethod(lambda doc: doc)

    def active(self, kind=None):
        return self.docs[0]

    def activate(self, doc):
        self.activated.append(doc)


@pytest.fixture
def sw(monkeypatch, tmp_path: Path):
    fake = FakeSW()
    monkeypatch.setattr(tools_doc, "SW", fake)
    monkeypatch.setattr(tools_release, "SW", fake)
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


def test_a_bad_name_is_refused_before_the_import(sw, monkeypatch):
    (sw.ws / "motor.step").write_text("")
    (sw.ws / "old.sldprt").write_text("")
    sw.app.LoadFile4 = lambda *a: pytest.fail("the file was imported")
    for name in ("motor.stl", "old.sldprt", "../motor.sldprt", "."):
        with pytest.raises(SwError):
            tools_doc.import_file("motor.step", save_as=name)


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
def shop(sw, monkeypatch):
    """A part and its drawing, ready to release, with exports that write small files."""
    part, drawing = Doc(sw.ws / "brk.sldprt", PartNo="BRK-1", Revision=(3, "7")), Doc(sw.ws / "brk.slddrw", 3)
    drawing.views = [("Sheet1", part, "Default")]
    part.levels["Default"] = Properties(Revision="7")
    for d in (part, drawing):
        Path(d.path).write_text("native")
    sw.docs = [drawing, part]
    shop = types.SimpleNamespace(part=part, drawing=drawing, rows=[], fail=None, releases=sw.ws / "releases")

    def row(doc, rev, *_):
        shop.rows.append(rev)
        return "added", shop.rows.pop

    def export(path, step_ap="auto"):
        if shop.fail == Path(path).suffix:
            raise SwError("Export blocked: no licence.")
        Path(path).write_text("issued")
        return {"file": path}

    monkeypatch.setattr(tools_release, "_add_revision_row", row)
    monkeypatch.setattr(tools_release, "_rebuild_errors", lambda d: [])
    monkeypatch.setattr(tools_release, "export", export)
    monkeypatch.setattr(tools_release, "export_marking", lambda *a: ("", []))
    shop.release = lambda rev, **kw: tools_release.release(rev, "CHANGED", "QA", **kw)
    return shop


def test_a_failed_release_is_taken_back_and_can_be_repeated(shop):
    shop.fail = ".pdf"  # the second export, after the documents were stamped and saved
    with pytest.raises(SwError, match="Export blocked: no licence. Nothing was released. The revision stamp was taken back."):
        shop.release("A")
    assert shop.rows == [] and not (shop.releases / "BRK-1").exists() and not (shop.releases / "release_log.csv").exists()
    assert shop.part.levels[""].rows == {"PartNo": (30, "BRK-1"), "Revision": (3, "7")} and shop.drawing.levels[""].rows == {}
    assert shop.part.levels["Default"].rows == {"Revision": (30, "7")}
    assert shop.part.saves == shop.drawing.saves == 2  # with the stamp, and again without it
    shop.fail = None
    done = shop.release("A")
    assert shop.rows == ["A"] and done["history"] == ["A"] and done["previous"] is None
    assert shop.part.levels["Default"].rows["Revision"] == (30, "A")  # $PRPSHEET reads the configuration's before the file's


def test_a_failed_save_stops_the_release(shop):
    shop.drawing.save_result = (False, 2, 0)
    with pytest.raises(SwError, match="Could not save .*brk.slddrw: swReadOnlySaveError") as e:
        shop.release("A")
    assert "Nothing was released" in str(e.value) and shop.rows == [] and not (shop.releases / "BRK-1").exists()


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


def test_the_manifest_holds_the_head_of_the_audit_log(sw, shop):
    a = sw.start()
    a.audit.record("extrude", {"depth": 5}, True)
    head = json.loads((Path(shop.release("A")["folder"]) / "manifest.json").read_text(encoding="utf-8"))["audit"]
    assert head == a.audit.head() and head["seq"] == 1


# ------------------------------------------------------------------------------------------ read-only mode


def test_mixed_tools_say_when_they_change_something(sw):
    from solidworks_mcp import server  # noqa: F401 - registers every tool

    sw.start(audit_enabled=False, read_only=True)
    tools = {f.__name__: f for f, _ in registry.TOOLS}
    for name, args in (("open_document", {"path": "a.sldprt"}), ("custom_properties", {"set": {"a": "b"}}), ("equations", {"delete": [0]}),
                       ("configurations", {"action": "delete", "name": "x"}), ("document_settings", {"decimals": 0}),
                       ("sheets", {"action": "activate", "name": "x"}), ("annotation_views", {"action": "create"}),
                       ("view_dimensions", {"view": "v", "arrange": True}), ("screenshot", {"save_as": "x.png"}),
                       ("configuration_table", {"export_csv": "x.csv"}), ("configuration_table", {"rows": [{"config": "a"}]}),
                       ("cut_list", {}), ("save_document", {}), ("export", {"path": "x.step"})):
        with pytest.raises(SwError, match="read-only mode"):
            tools[name](**args)
    # these get as far as looking for a document, or the file
    for name, args in (("open_document", {"path": "a.sldprt", "read_only": True}), ("activate_document", {"name": "a"})):
        with pytest.raises(SwError, match="does not exist|No open document"):
            tools[name](**args)
    sw.docs = [Doc(sw.ws / "a.sldprt", PartNo="BRK-1")]
    assert json.loads(tools["custom_properties"]())["properties"] == {"PartNo": "BRK-1"}
