"""Releases of an assembly with its parts, and where a file is used, without SolidWorks (the stand-ins of test_doc.py)."""

import datetime as dt
import json
import math
import os
import re
import subprocess
import types
import zipfile
import zlib
from pathlib import Path

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest
import pywintypes
import test_doc
from test_doc import Doc, Properties, RevisionTable, component

from solidworks_mcp import (
    pmi,
    registry,
    relink,
    tools_doc,
    tools_drawing,
    tools_features,
    tools_inspect,
    tools_release,
    tools_sheetmetal,
    tools_sketch,
    whereused,
)
from solidworks_mcp.config import Settings
from solidworks_mcp.errors import SwError

sw = test_doc.sw  # the fixture

# ------------------------------------------------------------------------------------------ revisions


@pytest.mark.parametrize("rev, following", [
    ("-", "A"), ("A", "B"), ("H", "J"), ("N", "P"), ("P", "R"), ("R", "T"), ("W", "Y"), ("Y", "AA"), ("Z", "AA"), ("S", "T"), ("AA", "AB"), ("AY", "BA"),
    ("YY", "AAA"), ("1", "2"), ("01", "02"), ("09", "10"), ("99", "100"), ("P1", "P2"), ("A1", "A2"), ("A9", "A10"), ("1A", "1B"), ("--", None), ("A-", None),
    ("99999999", None), ("YYYYYYYY", None)])
def test_the_revision_that_would_follow(rev, following):
    assert tools_release._next_rev(rev) == following
    if following:
        assert tools_release._rev_key(following) > tools_release._rev_key(rev)


def test_the_first_revision_of_the_same_scheme():
    assert [tools_release._first_rev(r) for r in ("B", "-", "3", "02", "P4", "1A")] == ["A", "A", "1", "01", "P1", "A"]


# ------------------------------------------------------------------------------------------ an assembly with its parts


@pytest.fixture
def kit(sw, monkeypatch):
    """top uses sub, pin and block; sub uses pin. The pin has a drawing."""
    parts = {n: Doc(sw.ws / f"{n}.{'sldasm' if n in ('top', 'sub') else 'sldprt'}", 2 if n in ("top", "sub") else 1, PartNo=no, visible=n == "top")
             for n, no in (("top", "A-1"), ("sub", "S-1"), ("pin", "P-1"), ("block", "P-2"))}
    k = types.SimpleNamespace(**parts, drawing=Doc(sw.ws / "pin.slddrw", 3), closed=[], made=[], flat=None, fail=set(), errors={}, log=sw.ws / "releases" / "release_log.csv", ws=sw.ws)
    k.drawing.views = [("Sheet1", k.pin, "Default")]
    for d in (k.top, k.sub, k.pin, k.block):
        d.levels["Default"] = Properties()
    for doc, used in ((k.pin, ()), (k.block, ()), (k.sub, (k.pin,)), (k.top, (k.sub, k.pin, k.block)), (k.drawing, (k.pin,))):
        Path(doc.path).write_text("\n".join([doc.title, *(u.path for u in used)]))
    k.sub.components = [component("pin-1", k.pin)]
    k.top.components = [component("block-1", k.block), component("pin-1", k.pin), component("sub-1", k.sub), component("sub-1/pin-1", k.pin)]
    sw.docs = [k.top, k.sub, k.pin, k.block, k.drawing]
    sw.active = lambda kind=None: k.top
    sw.app.CloseDoc = lambda path: k.closed.append(Path(path).name)

    def export(path, step_ap="auto", mesh=None):
        if Path(path).name in k.fail:
            raise SwError("Export blocked: no licence.")
        k.made.append((Path(path).name, sw.activated[-1].title))  # an export is made of the active document
        Path(path).write_text("issued")
        return {"file": path}

    def flat(model):
        if model is not k.flat:
            raise SwError("A flat_dxf export needs a sheet metal part.")

    add_row = tools_release._add_revision_row
    vars(sw.C).update({f"swRevisionTableColumnType_{n}": i for i, n in enumerate(("Zone", "Revision", "Description", "Date", "Approved"), 1)})
    monkeypatch.setattr(tools_drawing, "SW", sw)
    monkeypatch.setattr(tools_drawing, "_view_things", lambda drw: [])
    monkeypatch.setattr(tools_drawing, "_fixed_things", lambda drw, table: [])
    monkeypatch.setattr(tools_release, "_check_flat", flat)
    monkeypatch.setattr(tools_release, "_add_revision_row", lambda d, *a: add_row(d, *a) if d.revision_tables else "added")
    monkeypatch.setattr(tools_release, "_rebuild_errors", lambda d, rebuild=True: k.errors.get(Path(d.path).name, []))
    monkeypatch.setattr(tools_release, "export", export)
    monkeypatch.setattr(tools_sheetmetal, "flat_pattern", lambda export: {"exported": tools_release.export(export)})
    k.release = lambda rev="A", given=None, **kw: tools_release.release(rev, "FIRST", "QA", exports=kw.pop("exports", ["step"]), components="release", component_revisions=given, **kw)
    k.logged = lambda: list(dict.fromkeys((r["part_no"], r["revision"]) for r in tools_release._log_rows(k.log)))

    def draw(name, *configurations, of=k.block):
        """Another drawing beside the parts."""
        d = Doc(sw.ws / f"{name}.slddrw", 3)
        d.views = [("Sheet1", of, c) for c in configurations or ("Default",)]
        Path(d.path).write_text("\n".join([d.title, of.path]))
        sw.docs.append(d)
        return d

    def alone(doc, rev="A", **kw):
        """A release of one document by itself."""
        with monkeypatch.context() as m:
            m.setattr(sw, "active", lambda kind=None: doc)
            return tools_release.release(rev, "FIRST", "QA", **{"exports": ["step"], **kw})

    k.draw, k.alone = draw, alone
    return k


@pytest.fixture
def dashes(kit):
    """The block has two dash numbers, and top uses both."""
    kit.block.levels = {"": Properties(), "-001": Properties(PartNo="BRK-001"), "-002": Properties(PartNo="BRK-002")}
    kit.block.active = "-001"
    kit.top.components[:1] = [component("block-1", kit.block, "-001"), component("block-2", kit.block, "-002")]
    return kit


ALL = {"P-1": "A", "P-2": "A", "S-1": "A"}
DASHES = {"P-1": "A", "S-1": "A", "BRK-001": "A", "BRK-002": "A"}


def _files(ws):
    return {p: p.read_bytes() for p in ws.rglob("*") if p.is_file()}


def test_the_plan_of_an_assembly_asks_for_revisions_and_touches_nothing(kit):
    before = _files(kit.ws)
    out = kit.release("B", dry_run=True, exports=["step", "pdf"])
    assert out["ready"] is False and out["suggested_revisions"] == ALL
    assert [(s["file"], s["state"], s["exports"]) for s in out["plan"]] == [
        ("pin.sldprt", "not released", ["step", "pdf"]), ("block.sldprt", "not released", ["step"]), ("sub.sldasm", "not released", ["step"])]
    assert out["plan"][0]["drawing"] == "pin.slddrw" and "revision" not in out["plan"][0]
    assert "pin.sldprt (P-1): it is not released; give its revision in component_revisions ('A' would be next), or name it in standard_parts" in out["problems"][0]
    assert not any("pdf" in p for p in out["problems"]) and "top.sldasm: it has no drawing beside it. The parts that have a drawing go out with pdf, the assembly without." in out["warnings"]
    assert not any("Not every component" in p for p in out["problems"])  # they are about to be
    kit.flat = kit.block  # a sheet metal part gets its blank
    ready = kit.release("B", ALL, dry_run=True)
    assert ready["plan"][1]["exports"] == ["step", "flat_dxf"]
    assert ready["ready"] and ready["problems"] == [] and "suggested_revisions" not in ready and [s["revision"] for s in ready["plan"]] == ["A"] * 3
    assert _files(kit.ws) == before and not kit.log.exists() and all(d.saves == 0 for d in (kit.top, kit.sub, kit.pin, kit.block))
    with pytest.raises(SwError, match="Nothing was released, because 3 things stand in the way: pin.sldprt"):
        kit.release("B")
    assert _files(kit.ws) == before
    # what had no window has none again
    assert {"pin.sldprt", "block.sldprt", "sub.sldasm"} <= set(kit.closed) and "top.sldasm" not in kit.closed


def test_parts_are_released_before_what_they_go_into(kit):
    done = kit.release("B", ALL)
    assert kit.logged() == [("P-1", "A"), ("P-2", "A"), ("S-1", "A"), ("A-1", "B")]
    assert kit.made == [("P-1_A.step", "pin.sldprt"), ("P-2_A.step", "block.sldprt"), ("S-1_A.step", "sub.sldasm"), ("A-1_B.step", "top.sldasm")]
    assert [(r["part_no"], r["revision"]) for r in done["released"]] == [("P-1", "A"), ("P-2", "A"), ("S-1", "A")] and done["revision"] == "B" and "skipped" not in done
    assert done["components"] == {"block.sldprt": "P-2 A", "pin.sldprt": "P-1 A", "sub.sldasm": "S-1 A"}
    assert "pin.slddrw" in done["released"][0]["files"] and "block.slddrw" not in done["released"][1]["files"]
    manifest = json.loads((Path(done["released"][2]["folder"]) / "manifest.json").read_text(encoding="utf-8"))
    assert [(c["part_no"], c["revision"], c["state"]) for c in manifest["components"]] == [("P-1", "A", "as released")]
    # nothing changed: only the assembly gets a new revision, and a changed part is found with its next one
    again = kit.release("C")
    assert "released" not in again or again["released"] == []
    assert again["skipped"] == {"block.sldprt": "P-2 A", "pin.sldprt": "P-1 A", "sub.sldasm": "S-1 A"} and kit.logged()[4:] == [("A-1", "C")]
    kit.pin.Save3()
    plan = kit.release("D", dry_run=True)
    assert plan["suggested_revisions"] == {"P-1": "B"} and "changed since its release A; give its revision in component_revisions ('B' would be next)" in plan["problems"][0]
    done = kit.release("D", {"pin.sldprt": "b"})
    assert kit.logged()[5:] == [("P-1", "B"), ("A-1", "D")]
    assert any("S-1 A was issued with P-1 A (now B), so its issued files show the older part" in w for w in done["warnings"])
    done = kit.release("E", {"S-1": "B"})  # on demand, although its own file is unchanged
    assert kit.logged()[7:] == [("S-1", "B"), ("A-1", "E")] and "warnings" not in done


def test_every_file_is_made_of_its_own_document(kit):
    kit.flat = kit.pin
    out = kit.release("A", ALL, exports=["step", "pdf", "flat_dxf"])
    assert kit.made == [("P-1_A.step", "pin.sldprt"), ("P-1_A.pdf", "pin.slddrw"), ("P-1_A_FLAT.dxf", "pin.sldprt"), ("P-2_A.step", "block.sldprt"), ("S-1_A.step", "sub.sldasm"),
                        ("A-1_A.step", "top.sldasm")]
    assert out["released"][0]["files"] == ["pin.sldprt", "pin.slddrw", "P-1_A.step", "P-1_A.pdf", "P-1_A_FLAT.dxf"] and len(out["warnings"]) == 1


def test_what_a_flat_blank_says_reaches_the_release(kit, monkeypatch):
    kit.flat = kit.pin
    monkeypatch.setattr(tools_sheetmetal, "flat_pattern", lambda export: {"exported": tools_release.export(export) | {"note": "2 of its lines are not in the file."}, "warning": "The part is bent.", "note": "The file holds Layout."})
    said = kit.release("A", ALL, exports=["step", "flat_dxf"])["warnings"]
    assert {f"pin.sldprt: P-1_A_FLAT.dxf: {s}" for s in ("The part is bent.", "The file holds Layout.", "2 of its lines are not in the file.")} <= set(said)


def test_the_assembly_goes_out_without_what_it_has_no_drawing_for(kit):
    plan = lambda rev, given, *exports: kit.release(rev, given, exports=[*exports], dry_run=True)
    assert plan("A", ALL, "step", "flat_dxf")["warnings"] == ["There is no flat_dxf: none of the parts that are released is sheet metal."]
    # its drawing is only not named: it does not go out without it
    d = kit.draw("top", of=kit.top)
    out = plan("A", ALL, "step", "pdf")
    assert len(out["problems"]) == 1 and out["problems"][0].endswith(f"pass drawing='{d.path}'.") and "top.slddrw beside top.sldasm shows it" in out["problems"][0]
    Path(d.path).unlink()
    # when the assembly itself fails, the call that is left has no part with a PDF
    kit.fail = {"A-1_A.step"}
    with pytest.raises(SwError, match="what is as it was released is left alone. Take pdf out of exports: the parts that have a drawing are out."):
        kit.release("A", ALL, exports=["step", "pdf"])
    kit.fail = set()
    assert any("pdf and dxf are made from the drawing" in p for p in plan("A", None, "step", "pdf")["problems"])
    assert [f["file"] for f in kit.release("A")["files"]] == ["top.sldasm", "A-1_A.step"]


def test_the_drawing_of_the_assembly_is_not_left_behind(kit, sw):
    """It has another name than the assembly. As long as it is open, or was in the last release, the assembly does not go out without it."""
    d = kit.draw("GENERAL ARRANGEMENT", of=kit.top)
    plan = lambda rev, **kw: kit.release(rev, kw.pop("given", None), exports=["step", "pdf"], dry_run=True, **kw)
    out = plan("A", given=ALL)
    assert len(out["problems"]) == 1 and f"GENERAL ARRANGEMENT.slddrw is open and shows top.sldasm: make top.sldasm active again and pass drawing='{d.path}'" in out["problems"][0]
    d.views.append(("Sheet1", kit.pin, "Default"))  # one that shows something else as well can be that of a larger assembly
    assert plan("A", given=ALL)["ready"]
    d.views.pop()
    kit.release("A", ALL, exports=["step", "pdf"], drawing=d.path)
    sw.docs.remove(d)
    out = plan("B")
    assert len(out["problems"]) == 1 and "A-1 A was issued with GENERAL ARRANGEMENT.slddrw: open it (open_document)" in out["problems"][0] and "If top.sldasm has no drawing any more" in out["problems"][0]
    assert "A-1 A was issued with" in tools_release.release("B", "x", "QA", exports=["step", "pdf"], components="check", dry_run=True)["problems"][0]
    kit.release("B")  # the way out that it names: once without
    kit.pin.Save3()
    assert plan("C", given={"P-1": "B"})["ready"]


def test_a_part_whose_drawing_is_in_another_folder(kit):
    (kit.ws / "drawings").mkdir()
    d = kit.draw("drawings/block")
    kit.alone(kit.block, drawing=d.path)
    d.Save3()
    given = {"P-1": "A", "S-1": "A"}
    out = kit.release("A", given, dry_run=True)
    assert out["ready"] and out["components"]["block.sldprt"] == "P-2 A"
    assert "Whether the drawing changed since the release was not looked at for P-2 A (block.slddrw), because it is not beside the part." in out["warnings"]
    kit.block.Save3()
    out = kit.release("A", given | {"P-2": "B"}, dry_run=True)
    assert len(out["problems"]) == 1 and out["problems"][0].startswith("block.sldprt (P-2): P-2 A was issued with block.slddrw, and no drawing beside the part shows P-2. Release it by itself")
    kit.alone(kit.block, "B")  # it has no drawing any more
    assert kit.release("A", given, dry_run=True)["ready"]


def test_a_drawing_under_another_name(kit):
    kit.release("A", ALL)
    new = kit.ws / "P-1.slddrw"
    Path(kit.drawing.path).rename(new)
    kit.drawing.path = str(new)
    out = kit.release("B", dry_run=True)
    assert out["ready"] and "warnings" not in out  # the bytes are those that were issued
    kit.drawing.Save3()
    out = kit.release("B", dry_run=True)
    assert out["ready"] and ["P-1 A was issued with pin.slddrw, which is not here any more. If P-1.slddrw is that drawing under a new name" in w for w in out["warnings"]] == [True]


def test_a_drawing_that_changed_is_a_reason_for_a_release(kit):
    kit.release("A", ALL, exports=["step", "pdf"], dry_run=True)
    kit.release("A", ALL)
    kit.drawing.Save3()
    plan = kit.release("B", dry_run=True)
    assert plan["suggested_revisions"] == {"P-1": "B"} and plan["plan"][0]["state"] == "its drawing changed since its release"
    kit.release("B", {"P-1": "B"})
    # one that a part got after its release is no reason, but it is told of
    kit.draw("block")
    out = kit.release("C", dry_run=True)
    assert out["ready"] and out["plan"] == [] and "block.sldprt: block.slddrw beside it has not been released. Name P-2 in component_revisions to issue it." in out["warnings"]
    kit.release("C", {"P-2": "B"})
    assert not any("block.slddrw" in w for w in kit.release("D", dry_run=True).get("warnings", []))


def test_two_dash_numbers_on_one_drawing(dashes):
    drawing = dashes.draw("block", "-001", "-002")
    done = dashes.release("A", DASHES)
    assert [(r["part_no"], "block.slddrw" in r["files"]) for r in done["released"]] == [("P-1", False), ("BRK-001", True), ("BRK-002", True), ("S-1", False)]
    assert [dashes.block.levels[c].rows["Revision"][1] for c in ("-001", "-002")] == ["A", "A"] and dashes.block.active == "-001"
    out = dashes.release("B", dry_run=True)  # each of the two releases saved the drawing, which is no change of what it shows
    assert out["ready"] and out["plan"] == [] and not any("slddrw" in w for w in out["warnings"])
    drawing.Save3()
    assert dashes.release("B", dry_run=True)["suggested_revisions"] == {"BRK-001": "B", "BRK-002": "B"}
    out = dashes.release("B", {"BRK-001": "B", "BRK-002": "C"})
    assert any("block.slddrw belongs to BRK-001 B, BRK-002 C, but a drawing has one Revision property and one revision block, which will say C" in w for w in out["warnings"])
    out = dashes.release("C", dry_run=True)  # nothing is to be done, but whether the drawing was edited in between is not known
    assert out["ready"] and out["plan"] == [] and any("block.slddrw was released again with BRK-002 C after BRK-001 B." in w for w in out["warnings"])


def test_the_revision_block_of_a_shared_drawing_does_not_go_back(dashes):
    """-001 is at B with the drawing. The new -002 goes on from there: at A the row that was issued would be written over."""
    drawing, table, both = dashes.draw("block", "-001", "-002"), RevisionTable(), dashes.top.components
    drawing.revision_tables = {"Sheet1": table}
    rel = lambda rev, given, text, **kw: tools_release.release(rev, text, "QA", exports=["step"], components="release", component_revisions=given, **kw)
    dashes.top.components = [c for c in both if c.ReferencedConfiguration != "-002"]
    rel("A", {"P-1": "A", "S-1": "A", "BRK-001": "A"}, "INITIAL RELEASE")
    dashes.block.Save3()
    rel("B", {"BRK-001": "B"}, "ECO-1")
    dashes.top.components = both
    issued = [r[:2] for r in table.cells[2:]]
    assert issued == [["A", "INITIAL RELEASE"], ["B", "ECO-1"]]
    plan = rel("C", None, "ECO-2", dry_run=True)
    assert plan["suggested_revisions"] == {"BRK-002": "C"} and any("block.slddrw belongs to BRK-001 B, BRK-002 C, but" in w and "which will say C" in w for w in plan["warnings"])
    for rev, said in (("A", "block.slddrw went out with BRK-001 B, .* with BRK-002 A it would go back. Release BRK-002 at a revision after B \\('C'\\)"),
                      ("B", "block.slddrw went out with BRK-001 B, 'ECO-1'. With BRK-002 B that row .* would be written over. Give BRK-002 the next revision \\('C'\\)")):
        assert len(rel("C", {"BRK-002": rev}, "ECO-2", dry_run=True)["problems"]) == 1
        with pytest.raises(SwError, match=said):
            rel("C", {"BRK-002": rev}, "ECO-2")
        dashes.block.active = "-002"  # nor by itself
        with pytest.raises(SwError, match=said):
            dashes.alone(dashes.block, rev, drawing=drawing.path)
        dashes.block.active = "-001"
    assert [r[:2] for r in table.cells[2:]] == issued and drawing.levels[""].rows["Revision"][1] == "B"
    rel("C", plan["suggested_revisions"], "ECO-2")
    assert [r[:2] for r in table.cells[2:]] == [*issued, ["C", "ECO-2"]] and drawing.levels[""].rows["Revision"][1] == "C"
    # in one call the drawing goes out with the earlier revision first
    drawing.Save3()
    plan = rel("D", {"BRK-001": "E", "BRK-002": "D"}, "ECO-3", dry_run=True)
    assert plan["ready"] and [s["part_no"] for s in plan["plan"]] == ["BRK-002", "BRK-001"] and any("which will say E" in w for w in plan["warnings"])
    rel("D", {"BRK-001": "E", "BRK-002": "D"}, "ECO-3")
    assert [r[0] for r in table.cells[2:]] == ["A", "B", "C", "D", "E"] and drawing.levels[""].rows["Revision"][1] == "E"


def test_a_shared_drawing_when_the_second_number_fails(dashes):
    """The first dash number is out with the drawing at A. The repeated call gives the second one the same revision and row."""
    drawing, table = dashes.draw("block", "-001", "-002"), RevisionTable()
    drawing.revision_tables = {"Sheet1": table}
    dashes.fail = {"BRK-002_A.step"}
    with pytest.raises(SwError, match="BRK-002 A. was not released.*stay released: P-1 A, BRK-001 A"):
        dashes.release("A", DASHES)
    dashes.fail = set()
    dashes.release("A", {k: v for k, v in DASHES.items() if k not in ("P-1", "BRK-001")})
    assert ("BRK-002", "A") in dashes.logged() and [r[:2] for r in table.cells[2:]] == [["A", "FIRST"]]


def test_a_row_before_the_last_revision_is_not_filled_in(kit):
    """Rows that the release log knows nothing of: the block on the drawing says itself which revision is the last."""
    table = RevisionTable()
    for rev in "1BA":
        table.SetText(table.GetRowNumberForId(table.AddRevision(rev)), 1, f"{rev}, BY HAND")
    kit.drawing.revision_tables = {"Sheet1": table}
    said = "The revision block of pin.slddrw has A as its last revision, and a row for B before it"
    assert [said in p for p in kit.alone(kit.pin, "B", drawing=kit.drawing.path, dry_run=True)["problems"]] == [True]
    with pytest.raises(SwError, match=said):
        kit.alone(kit.pin, "B", drawing=kit.drawing.path)
    with pytest.raises(SwError, match=said):  # nor when it gets that far
        tools_release._add_revision_row(kit.drawing, "B", "x", "QA", "3", [])
    kit.alone(kit.pin, "A", drawing=kit.drawing.path)
    assert [r[:2] for r in table.cells[2:]] == [["1", "1, BY HAND"], ["B", "B, BY HAND"], ["A", "FIRST"]]
    table.cells.reverse()  # a block with its headers at the bottom
    table.ids.reverse()
    table.upwards, table.GetColumnType = True, lambda c: c + 2
    kit.alone(kit.pin, "C", drawing=kit.drawing.path)
    assert [r[:2] for r in table.cells[:2]] == [["C", "FIRST"], ["A", "FIRST"]]
    with pytest.raises(SwError, match="has C as its last revision, and a row for A before it"):
        tools_release._add_revision_row(kit.drawing, "A", "x", "QA", "3", [])


def test_hidden_cells_of_a_revision_block_do_not_count(kit):
    """The column for the zone and the row of revision A are hidden. SolidWorks counts them only for who asks for their text."""
    table = RevisionTable()
    kit.drawing.revision_tables = {"Sheet1": table}
    kit.pin.levels[""].Add3("Revision", 30, "A", 2)
    table.cells.append(["B", "SECOND", "1/2/2026"])
    table.ids.append(2)
    table.Text2 = lambda r, c, hidden_too: [["", *row] for row in (*table.cells[:2], ["A", "FIRST", "1/1/2026"], *table.cells[2:])][r][c] if hidden_too else table.cells[r][c]
    assert tools_release._last_in_block(table) == "B" and tools_release._row_to_fill("pin.slddrw", table, "A") is None
    kit.alone(kit.pin, "B", drawing=kit.drawing.path)
    assert [r[:2] for r in table.cells[2:]] == [["B", "FIRST"]]


class ApprovedTable(RevisionTable):
    """A revision block with a column for who approved."""
    ColumnCount = 4

    def __init__(self):
        super().__init__()
        for row, text in zip(self.cells, ("", "APPROVED")):
            row.append(text)


def test_an_issued_row_keeps_its_date_and_approver(dashes, monkeypatch):
    """-001 went out at A in January. When -002 follows at A in June, the row on the drawing is still that of the issued one."""
    class Day(dt.date):
        month = 1
        today = classmethod(lambda cls: dt.date(2026, cls.month, 10))

    drawing, table, block = dashes.draw("block", "-001", "-002"), ApprovedTable(), dashes.block
    drawing.revision_tables = {"Sheet1": table}
    monkeypatch.setattr(tools_release, "dt", types.SimpleNamespace(date=Day, datetime=dt.datetime))
    monkeypatch.setattr(tools_release.SW, "active", lambda kind=None: block)

    def rel(number, rev, who, **kw):
        block.active = number
        return tools_release.release(rev, "FIRST", who, drawing=drawing.path, exports=["step"], **kw)

    assert "warnings" not in rel("-001", "A", "J. SMITH")
    issued = ["A", "FIRST", "2026-01-10", "J. SMITH"]
    assert "warnings" not in rel("-002", "A", "J. SMITH", dry_run=True)  # as in one call for all
    Day.month = 6
    said = "Row A of the revision block of block.slddrw keeps 2026-01-10, J. SMITH, of BRK-001 A. The drawing's properties ReleaseDate and ApprovedBy become those of BRK-002"
    out = rel("-002", "A", "M. KAYA", dry_run=True)
    assert out["ready"] and [said in w for w in out["warnings"]] == [True]
    assert ["keeps 2026-01-10, of BRK-001 A" in w for w in rel("-002", "A", "J. SMITH", dry_run=True)["warnings"]] == [True]  # repeated on another day
    table.cells[2][3] = ""  # what the row does not say yet is filled in, and taken out again
    dashes.fail = {"BRK-002_A.step"}
    with pytest.raises(SwError, match="The revision stamp was taken back"):
        rel("-002", "A", "M. KAYA")
    assert table.cells[2:] == [[*issued[:3], ""]]
    dashes.fail = set()
    done = rel("-002", "A", "M. KAYA")
    assert table.cells[2:] == [[*issued[:3], "M. KAYA"]] and ["keeps 2026-01-10, of BRK-001 A" in w for w in done["warnings"]] == [True]
    assert [drawing.levels[""].rows[n][1] for n in ("ReleaseDate", "ApprovedBy")] == ["2026-06-10", "M. KAYA"]
    table.SetText(table.GetRowNumberForId(table.AddRevision("B")), 3, "nobody")  # a row that was prepared, and not issued
    assert "warnings" not in rel("-001", "B", "J. SMITH") and table.cells[3] == ["B", "FIRST", "2026-06-10", "J. SMITH"]


def test_an_unrelated_drawing_of_the_same_name(dashes):
    """block.slddrw went out with -001 at A and B. The block.slddrw of Q-9, in another folder, went out after it."""
    drawing, table, block = dashes.draw("block", "-001", "-002"), RevisionTable(), dashes.block
    drawing.revision_tables = {"Sheet1": table}
    for rev in "AB":
        dashes.alone(block, rev, drawing=drawing.path)
    (dashes.ws / "other").mkdir()
    q = Doc(dashes.ws / "other" / "q.sldprt", 1, PartNo="Q-9")
    q.levels["Default"] = Properties()
    Path(q.path).write_text("q")
    tools_release.SW.docs.append(q)
    other, given = dashes.draw("other/block", of=q).path, {"P-1": "A", "S-1": "A", "BRK-002": "B"}
    for rev in "AF":
        dashes.alone(q, rev, drawing=other)
        assert dashes.release("A", dry_run=True)["suggested_revisions"]["BRK-002"] == "C"
        out = tools_release.release("A", "OTHER TEXT", "QA", exports=["step"], components="release", component_revisions=given, dry_run=True)
        assert len(out["problems"]) == 1 and "block.slddrw went out with BRK-001 B, 'FIRST'. With BRK-002 B that row of its revision block would be written over" in out["problems"][0]
    table.SetText(table.GetRowNumberForId(table.AddRevision("F")), 1, "BY HAND")  # the F that was issued is that of Q-9: this row is filled in
    dashes.release("A", given | {"BRK-002": "F"})
    assert [r[:2] for r in table.cells[2:]] == [["A", "FIRST"], ["B", "FIRST"], ["F", "FIRST"]]


@pytest.mark.parametrize("rows, following", [("ABC", "D"), ("CD", "E"), ("A", "A"), (["REV. C"], "A"), ("-", "A")])
def test_a_revision_block_from_before_the_log(kit, rows, following):
    """Rows by hand, of which the oldest may be gone. The one of a revision that has not been issued is filled in."""
    table = RevisionTable()
    for rev in rows:
        table.SetText(table.GetRowNumberForId(table.AddRevision(rev)), 1, "BY HAND")
    kit.drawing.revision_tables = {"Sheet1": table}
    plan = kit.release("A", dry_run=True)
    assert plan["suggested_revisions"] == ALL | {"P-1": following} and [f"('{following}' would be next)" in plan["problems"][0], len(plan["problems"])] == [True, 3]
    assert "goes back" not in str(plan)
    kit.release("A", plan["suggested_revisions"])
    assert table.cells[-1][:2] == [following, "FIRST"] and all(r[1] == "BY HAND" for r in table.cells[2:-1])


def test_a_revision_block_that_goes_back_is_told(kit):
    table = RevisionTable()
    for rev in "CD":
        table.AddRevision(rev)
    kit.drawing.revision_tables = {"Sheet1": table}
    said = ("With P-1 A the revision block of pin.slddrw goes back from D to A, and so does the drawing's Revision. Release a revision after D ('E') instead, unless A begins a new "
            "revision scheme.")
    for dry in (True, False):  # it can be meant so, and there is no release that after= could name
        assert said in kit.alone(kit.pin, "A", drawing=kit.drawing.path, dry_run=dry)["warnings"]
    assert [r[0] for r in table.cells[2:]] == ["C", "D", "A"]
    table.AddRevision("DRAFT")  # a word in place of a revision has no next one
    assert "goes back from A to 1" in str(kit.alone(kit.pin, "1", drawing=kit.drawing.path, dry_run=True)) and "DRAFU" not in str(kit.release("A", dry_run=True))
    for kw, back in (({}, True), ({"after": "A"}, False)):
        assert ("goes back from A to 1" in str(kit.alone(kit.pin, "1", drawing=kit.drawing.path, dry_run=True, **kw))) is back


def test_a_drawing_with_a_title_in_its_name(kit):
    """P-2 BRACKET.slddrw has neither the number nor the name of block.sldprt, but the block went out with it."""
    d, given = kit.draw("P-2 BRACKET"), {"P-1": "A", "S-1": "A"}
    kit.alone(kit.block, drawing=d.path)
    out = kit.release("A", given, dry_run=True)
    assert out["ready"] and "BRACKET" not in str(out)
    d.Save3()
    out = kit.release("A", given, dry_run=True)
    assert out["suggested_revisions"] == {"P-2": "B"} and [(s["state"], s["drawing"]) for s in out["plan"] if s["part_no"] == "P-2"] == [
        ("its drawing changed since its release", "P-2 BRACKET.slddrw")]
    kit.block.Save3()
    done = kit.release("A", given | {"P-2": "B"})
    assert [f for r in done["released"] for f in r["files"] if f.endswith("slddrw")] == ["pin.slddrw", "P-2 BRACKET.slddrw"]
    Path(d.path).write_text(f"{d.title}\n{kit.pin.path}")  # it is still there, and shows something else
    out = kit.release("B", dry_run=True)
    assert "block.sldprt: P-2 BRACKET.slddrw beside it does not show it and is left out." in out["warnings"] and "not beside the part" not in str(out)


def test_two_parts_on_one_drawing(kit):
    """pin.slddrw shows the pin and the block. Whichever goes out, the revision block goes on from the last one of both."""
    kit.drawing.views.append(("Sheet1", kit.block, "Default"))
    Path(kit.drawing.path).write_text("\n".join([kit.drawing.title, kit.pin.path, kit.block.path]))
    table = RevisionTable()
    kit.drawing.revision_tables = {"Sheet1": table}
    for doc, rev in ((kit.pin, "A"), (kit.block, "A"), (kit.block, "B")):
        kit.alone(doc, rev, drawing=kit.drawing.path)
    kit.release("A", {"S-1": "A"})
    kit.pin.Save3()
    plan = kit.release("B", dry_run=True)
    assert plan["suggested_revisions"] == {"P-1": "C"} and len(plan["problems"]) == 1 and "('C' would be next)" in plan["problems"][0]
    assert any("S-1 A was issued with P-1 A (now C)" in w for w in plan["warnings"])
    kit.release("B", plan["suggested_revisions"])
    kit.pin.Save3()
    kit.block.Save3()
    logged = kit.logged()
    out = kit.release("C", {"P-1": "E", "P-2": "D"}, dry_run=True)
    said = "pin.slddrw goes out with P-1 E before it, and has one revision block for all its part numbers: with P-2 D it would go back. Give P-2 the same revision or a later one."
    assert out["problems"] == [f"block.sldprt (P-2): {said}"]
    with pytest.raises(SwError, match="Nothing was released"):
        kit.release("C", {"P-1": "E", "P-2": "D"})
    assert kit.logged() == logged and kit.release("C", {"P-1": "D", "P-2": "E"}, dry_run=True)["ready"]
    kit.alone(kit.pin, "G")  # without the drawing, which is then at C still
    kit.pin.Save3()
    plan = kit.release("C", dry_run=True)
    assert plan["suggested_revisions"] == {"P-1": "H", "P-2": "H"}
    kit.release("C", plan["suggested_revisions"])
    assert [r[0] for r in table.cells[2:]] == ["A", "B", "C", "H"]


def test_a_dash_number_that_the_drawing_does_not_show(dashes):
    """block.slddrw shows -001 only and is at C. -002 is at A without a drawing, so B follows."""
    drawing, block = dashes.draw("block", "-001"), dashes.block
    for rev in "ABC":
        dashes.alone(block, rev, drawing=drawing.path)
    block.active = "-002"
    dashes.alone(block, "A")
    block.active = "-001"
    block.Save3()
    plan = dashes.release("A", dry_run=True)
    assert plan["suggested_revisions"] == {"P-1": "A", "S-1": "A", "BRK-001": "D", "BRK-002": "B"}
    assert any("(BRK-002): changed since its release A; give its revision in component_revisions ('B' would be next)." in p for p in plan["problems"])
    dashes.release("A", plan["suggested_revisions"])
    assert [r for n, r in dashes.logged() if n == "BRK-002"] == ["A", "B"]


def test_a_dash_number_with_a_drawing_of_its_own(dashes):
    first, own = dashes.draw("block", "-001"), dashes.draw("BRK-002", "-002")
    done = dashes.release("A", DASHES)
    assert [f for r in done["released"][1:3] for f in r["files"] if f.endswith("slddrw")] == ["block.slddrw", "BRK-002.slddrw"]
    own.Save3()
    assert dashes.release("B", dry_run=True)["suggested_revisions"] == {"BRK-002": "B"}
    # its views show another number than its name says: the next drawing is taken, and none when that does not show it either
    own.views, first.views = first.views, own.views
    plan = dashes.release("B", {"BRK-002": "B"}, dry_run=True)
    assert plan["ready"] and plan["plan"][0]["drawing"] == "block.slddrw"
    first.views = own.views
    plan = dashes.release("B", {"BRK-002": "B"}, dry_run=True)
    assert "drawing" not in plan["plan"][0] and any("shows BRK-001 and not BRK-002, which goes out without a drawing" in w for w in plan["warnings"])


def test_a_part_that_refers_to_another_one(kit, sw):
    """The block is the other hand of the pin. Its file stays the same when the pin changes, and its shape does not."""
    Path(kit.block.path).write_text(f"block\n{kit.pin.path}")
    kit.top.components.reverse()
    kit.release("A", ALL)
    assert [n for n, _ in kit.made[:2]] == ["P-1_A.step", "P-2_A.step"] and not kit.release("B", dry_run=True).get("warnings")
    kit.pin.Save3()
    said = "P-2 A refers to pin.sldprt (now P-1 B). If its shape comes from there"
    assert [any(said in w for w in kit.release("B", {"P-1": "B"}, dry_run=dry)["warnings"]) for dry in (True, False)] == [True, True]
    assert any(said in w for w in kit.release("C", dry_run=True)["warnings"])  # until it is released itself
    kit.release("C", {"P-2": "B"})
    assert not any("refers to" in w for w in kit.release("D", dry_run=True).get("warnings", []))
    # an original that is not in the assembly is no step of its release
    kit.top.components, kit.sub.components = [c for c in kit.top.components if c.GetModelDoc2() is not kit.pin], []
    assert not any("refers to" in w for w in kit.release("D", dry_run=True).get("warnings", []))
    kit.pin.Save3()
    assert any("P-2 B refers to pin.sldprt (saved again after its release P-1 B)" in w for w in kit.release("D", dry_run=True)["warnings"])


def test_an_original_is_released_before_what_was_made_of_it(kit):
    """By name the block goes before the pin. Saved after it with the new revision, the pin would look like changed since."""
    Path(kit.pin.path).write_text(f"pin\n{kit.block.path}")
    kit.release("A", ALL)
    assert [n for n, _ in kit.made] == ["P-2_A.step", "P-1_A.step", "S-1_A.step", "A-1_A.step"] and not kit.release("B", dry_run=True).get("warnings")


def test_a_sub_assembly_whose_release_has_no_list(kit):
    for d, drawing in ((kit.pin, kit.drawing.path), (kit.block, None), (kit.sub, None)):
        kit.alone(d, drawing=drawing)  # with components='ignore', the default
    assert not kit.release("A", dry_run=True).get("warnings")
    kit.pin.Save3()
    said = "S-1 A may show an older part in its issued files: its release does not record what it holds, and it uses pin.sldprt (now P-1 B)"
    assert [any(said in w for w in kit.release("A", {"P-1": "B"}, dry_run=dry)["warnings"]) for dry in (True, False)] == [True, True]
    out = tools_release.release("B", "x", "QA", exports=[], components="check", dry_run=True)
    assert out["ready"] and any(said in w for w in out["warnings"])


def test_first_releases_in_another_order_show_nothing_old(kit):
    """The block is made from the pin, and goes out before it. Only a new revision of the pin makes it old."""
    Path(kit.block.path).write_text(f"block\n{kit.pin.path}")
    for d in (kit.block, kit.sub, kit.pin):
        kit.alone(d, drawing=kit.drawing.path if d is kit.pin else None)
    news = lambda rev: [w for w in kit.release(rev, dry_run=True).get("warnings", []) if "refers to" in w or "may show" in w]
    assert news("A") == []
    kit.pin.Save3()
    kit.alone(kit.pin, "B", drawing=kit.drawing.path)
    assert [w[:44] for w in news("A")] == ["P-2 A refers to pin.sldprt (now P-1 B). If i", "S-1 A may show an older part in its issued f"]


def test_parts_that_refer_to_each_other(kit):
    Path(kit.block.path).write_text(f"block\n{kit.pin.path}")
    Path(kit.pin.path).write_text(f"pin\n{kit.block.path}")
    kit.release("A", ALL)
    news = lambda rev: [w[:38] for w in kit.release(rev, dry_run=True).get("warnings", []) if "refers to" in w]
    assert news("B") == []
    kit.pin.Save3()
    kit.release("B", {"P-1": "B"})
    assert news("C") == ["P-2 A refers to pin.sldprt (now P-1 B)"]
    kit.release("C", {"P-1": "C", "P-2": "B"})  # one of them has to go first
    assert news("D") == []


def test_a_part_outside_the_allowed_folders(kit, tmp_path: Path):
    lib = tmp_path / "library" / "block.sldprt"
    lib.parent.mkdir()
    lib.write_text("block")
    kit.block.path = str(lib)
    kit.block.Visible = False  # loaded for the assembly only
    out = kit.release("A", ALL, dry_run=True)
    assert out["ready"] is False and len(out["problems"]) == 1 and str(lib) in out["problems"][0] and "--root" in out["problems"][0] and "standard_parts" in out["problems"][0]
    assert kit.release("A", {"P-1": "A", "S-1": "A"}, standard_parts=["block*"])["skipped"]["block.sldprt"] == "standard part" and lib.read_text() == "block"
    kit.block.Visible = True  # somebody opened it, and may have it changed where it is
    out = kit.release("B", {"P-2": "A"}, dry_run=True)
    assert out["ready"] and any(f"{lib} is outside the server's allowed folders" in w for w in out["warnings"])


def test_a_component_whose_file_is_gone(kit):
    """Renamed or moved while SolidWorks has it in memory, it is in the assembly and can be compared with nothing."""
    kit.release("A", ALL)
    Path(kit.block.path).rename(kit.ws / "moved.sldprt")
    ask = lambda how, **kw: tools_release.release("B", "x", "QA", exports=[], components=how, **kw)
    for how in ("check", "release"):
        said = ask(how, dry_run=True)["problems"]
        assert len(said) == 1 and "block.sldprt" in said[0] and "it was moved, renamed or deleted while SolidWorks had it loaded" in said[0] and "action='replace'" in said[0]
    with pytest.raises(SwError, match="moved, renamed or deleted"):
        ask("check")
    out = ask("ignore")
    assert out["revision"] == "B" and any("moved, renamed or deleted" in w for w in out["warnings"])


def test_what_was_released_stays_when_the_next_one_fails(kit):
    kit.fail = {"S-1_A.step"}
    with pytest.raises(SwError) as e:
        kit.release("A", ALL)
    said = str(e.value)
    assert said.startswith("sub.sldasm (S-1 A) was not released: Export blocked: no licence.") and "they stay released: P-1 A, P-2 A" in said and "Nothing was released" not in said
    assert kit.logged() == [("P-1", "A"), ("P-2", "A")] and not (kit.ws / "releases" / "S-1" / "A").exists()
    kit.fail = {"A-1_A.step"}
    with pytest.raises(SwError, match="The assembly top.sldasm was not released: .*stay released: S-1 A"):
        kit.release("A", {"S-1": "A"})
    kit.fail = set()
    done = kit.release("A")
    assert kit.logged() == [("P-1", "A"), ("P-2", "A"), ("S-1", "A"), ("A-1", "A")] and done["skipped"]["sub.sldasm"] == "S-1 A"


def test_everything_is_checked_before_the_first_release(kit):
    kit.errors = {"sub.sldasm": ["Mate3"]}
    kit.block.read_only = True
    with pytest.raises(SwError, match=r"because 2 things stand.*block.sldprt \(P-2\): .*read-only.*sub.sldasm \(S-1\): .*Mate3"):
        kit.release("A", ALL)
    kit.errors, kit.block.read_only = {"top.sldasm": ["Mate1"]}, False
    with pytest.raises(SwError, match="because 1 thing stands.*Mate1"):
        kit.release("A", ALL)
    assert not kit.log.exists()
    kit.errors = {}
    for given, said in (({"P-9": "A"}, "component_revisions names P-9, which top.sldasm does not use. It uses P-1, P-2, S-1"), ({"P-1": "A.1"}, "P-1: 'A.1'")):
        with pytest.raises(SwError, match=said):
            kit.release("A", given)
    kit.release("B", ALL | {"P-1": "C"})
    kit.pin.Save3()
    for rev, said in (("C", "revision C is already released"), ("B", "revision B does not come after its last release C")):
        assert [said in p for p in kit.release("C", {"P-1": rev}, dry_run=True)["problems"]] == [True]


def test_files_opened_through_a_junction(kit, sw, monkeypatch, tmp_path: Path):
    """The assembly is open under Z, which stands for the workspace. SolidWorks knows a document only by the path it was opened with: under
    the other one it finds none, closes none and opens no second one."""
    z = tmp_path / "Z"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(z), str(kit.ws)], check=True, capture_output=True)
    for d in (kit.top, kit.sub, kit.pin, kit.block):
        d.path = str(z / Path(d.path).name)

    def opened(path, *_):
        if any(Path(d.path).name.lower() == Path(path).name.lower() for d in sw.docs):
            return None, 65536, 0
        kit.drawing.path = path
        sw.docs.append(kit.drawing)
        return kit.drawing, 0, 0

    sw.app.OpenDoc6 = opened
    sw.app.CloseDoc = lambda path: sw.docs.__setitem__(slice(None), [d for d in sw.docs if d.kind != 3 or d.path.lower() != path.lower()])
    monkeypatch.setattr(sw, "active", lambda kind=None: sw.activated[-1] if sw.activated else kit.top)
    sw.activated.append(kit.top)
    kit.drawing.changed = True  # somebody works on it
    assert kit.release("A", ALL, dry_run=True, exports=["step", "pdf"])["ready"] and kit.drawing in sw.docs and kit.drawing.changed
    sw.activated.append(kit.pin)
    assert tools_release._documents(str(z / "pin.slddrw")) == (kit.pin, kit.drawing)
    sw.activated.append(kit.top)
    sw.docs.remove(kit.drawing)  # nobody has it open
    out = kit.release("A", ALL, dry_run=True, exports=["step", "pdf"])
    assert out["ready"] and out["plan"][0]["exports"] == ["step", "pdf"] and kit.drawing not in sw.docs


def test_bought_in_parts_and_shared_numbers(kit):
    kit.draw("block")  # that of a bought-in part is nobody's release
    out = kit.release("A", {"P-1": "A", "S-1": "A"}, standard_parts=["BLOCK*"])
    assert not any("block" in w for w in out.get("warnings", [])) and out["skipped"] == {"block.sldprt": "standard part"} and out["components"]["block.sldprt"] == "standard part"
    manifest = json.loads((Path(out["folder"]) / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["components"][0]["state"] == "standard part" and len(manifest["components"][0]["sha256"]) == 64
    with pytest.raises(SwError, match="block.sldprt .* is not released"):
        tools_release.release("B", "x", "QA", exports=["step"], components="check")
    assert tools_release.release("B", "x", "QA", exports=["step"], components="check", standard_parts=["p-2"])["components"]["block.sldprt"] == "standard part"
    kit.block.levels[""].rows["PartNo"] = (30, "P-1")
    kit.block.Save3()
    said = kit.release("C", {"P-1": "B"}, dry_run=True)["problems"]
    assert any("its part number P-1 is that of pin.sldprt as well" in p for p in said)


def test_what_is_kept_inside_the_assembly(kit):
    inside = types.SimpleNamespace(Name2="KIT^top-1", GetModelDoc2=lambda: None, GetPathName=lambda: "C:\\Temp\\KIT^top.sldasm", IsVirtual=True, ReferencedConfiguration="", GetSuppression2=lambda: 2,
                                   IsHidden=lambda _: False)
    clip = types.SimpleNamespace(**(vars(inside) | {"Name2": "sub-1/clip^sub-1", "GetPathName": lambda: "C:\\Temp\\clip^sub.sldprt"}))
    kit.top.components += [inside, clip]
    out = kit.release("A", ALL, dry_run=True)
    assert out["problems"] == ["The sub-assembly KIT is kept inside top, so it cannot be released. Save it to its own file first with subassembly(action='save_out', name='KIT')."]
    assert any(w.startswith("clip is kept inside sub and goes out with it") for w in out["warnings"])


def test_the_drawing_of_a_part_has_to_show_it(kit):
    (kit.ws / "block.slddrw").write_text(kit.pin.path)
    out = kit.release("A", ALL, dry_run=True)
    assert "drawing" not in out["plan"][1] and any("block.slddrw beside it does not show it and is left out" in w for w in out["warnings"])
    beside = lambda p: [d.name.lower() for d in tools_release._drawings_beside(str(p), "P-2")[0]]
    (kit.ws / "p-2.slddrw").write_text(kit.block.path)  # by its part number
    assert beside(kit.block.path) == ["p-2.slddrw"]
    kit.draw("block")
    assert beside(kit.block.path) == ["p-2.slddrw", "block.slddrw"]
    # in a copied folder the drawing still names the part of the first one: which it shows is seen when it is open
    (kit.ws / "v2").mkdir()
    for n in ("block.sldprt", "block.slddrw"):
        (kit.ws / "v2" / n).write_bytes((kit.ws / n).read_bytes())
    assert beside(kit.ws / "v2" / "block.sldprt") == ["block.slddrw"]
    copy = Doc(kit.ws / "v2" / "block.sldprt", PartNo="P-2")
    copy.levels["Default"] = Properties()
    drawing = Doc(kit.ws / "v2" / "block.slddrw", 3)
    drawing.views = [("Sheet1", kit.block, "Default")]
    tools_release.SW.docs += [copy, drawing]
    step = tools_release._Step(tools_release._Used(copy.path, "P-2", copy, "Default"), "not released", None, "A", "A", Path(drawing.path))
    with pytest.raises(tools_release._OtherNumber, match="block.slddrw shows .*block.sldprt and not .*v2"):
        tools_release._with_documents(step, lambda *a: None)


def test_a_plan_leaves_the_mark_of_unsaved_changes(kit):
    """It goes with the window that a component gets for a moment, and the next release asks for it."""
    def close(path):
        next(d for d in (kit.sub, kit.pin, kit.block, kit.drawing) if d.path == path).changed = False

    tools_release.SW.app.CloseDoc = close
    kit.pin.changed = True
    out = kit.release("A", ALL, dry_run=True)
    assert kit.pin.changed and not kit.block.changed and any("unsaved changes of pin.sldprt" in w for w in out["warnings"])


def test_options_that_do_not_go_together(kit, sw):
    ask = lambda **kw: tools_release.release("A", "x", "QA", exports=[], **kw)
    with pytest.raises(SwError, match="component_revisions goes with"):
        ask(component_revisions={"P-1": "A"})
    with pytest.raises(SwError, match="standard_parts goes with"):
        ask(standard_parts=["*"], components="pack")
    sw.active = lambda kind=None: kit.pin
    sw.docs = [kit.pin]
    with pytest.raises(SwError, match="pin.sldprt is a part"):
        ask(components="release")


# ------------------------------------------------------------------------------------------ where a file is used


def _tree(folder: Path, **used):
    """Files that list the files they use, and a reader for them that counts."""
    files = {n: folder / n.replace("_", ".") for n in used}
    for n, uses in used.items():
        files[n].write_text(" ".join(uses))
    read = []

    def reader(p):
        read.append(p.name)
        names = p.read_text().split()
        return None if names == ["?"] else whereused.References(tuple(folder / n.replace("_", ".") for n in names))

    return files, reader, read


def test_the_lists_of_references_turned_round(tmp_path: Path):
    files, reader, read = _tree(tmp_path, pin_sldprt=[], sub_sldasm=["pin_sldprt"], top_sldasm=["sub_sldasm", "pin_sldprt"], big_sldasm=["top_sldasm"],
                                pin_slddrw=["pin_sldprt"], half_sldprt=["pin_sldprt"], other_sldasm=["half_sldprt"], odd_sldasm=["?"])
    (tmp_path / "~$top.sldasm").write_text("")
    (tmp_path / "releases").mkdir()
    (tmp_path / "releases" / "top.sldasm").write_text("pin_sldprt")
    found = whereused.find([tmp_path, tmp_path], skip=[tmp_path / "releases"])
    assert [p.suffix for p in found] == [".sldasm"] * 5 + [".slddrw"] + [".sldprt"] * 2
    cache: whereused.Cache = {}
    known, left = whereused.read(found, reader, cache, set(), 100)
    assert left == 0 and known[files["odd_sldasm"]] is None
    users = lambda name, known: whereused.users(files[name], known, whereused.Disk())
    rows = [(r["file"].name, r["kind"], r["direct"], r.get("via")) for r in users("pin_sldprt", known)]
    assert rows == [("sub.sldasm", "assembly", True, None), ("top.sldasm", "assembly", True, ["sub.sldasm"]), ("pin.slddrw", "drawing", True, None), ("half.sldprt", "part", True, None),
                    ("big.sldasm", "assembly", False, ["top.sldasm"]), ("other.sldasm", "assembly", False, ["half.sldprt"])]
    assert users("big_sldasm", known) == []
    # only what changed is read again, and what is open every time
    read.clear()
    files["sub_sldasm"].write_text("half_sldprt half_sldprt")
    os.utime(files["sub_sldasm"], (1, 1))
    known, _ = whereused.read(found, reader, cache, {whereused.key(files["top_sldasm"])}, 100)
    assert read == ["sub.sldasm", "top.sldasm"] and not any(r["file"].name == "sub.sldasm" and r["direct"] for r in users("pin_sldprt", known))
    # so many in a call, and the next call goes on
    cache.clear()
    assert [whereused.read(found, reader, cache, set(), 3)[1] for _ in range(3)] == [5, 2, 0]


def test_references_in_a_circle_and_moved_folders(tmp_path: Path):
    files, reader, _ = _tree(tmp_path, a_sldprt=["b_sldprt"], b_sldprt=["a_sldprt"])
    known, _ = whereused.read(whereused.find([tmp_path]), reader, {}, set(), 100)
    users = lambda known: whereused.users(files["a_sldprt"], known, whereused.Disk())
    assert [r["file"].name for r in users(known)] == ["b.sldprt"]
    top = tmp_path / "top.sldasm"
    known = {top: whereused.References((tmp_path / "old place" / "a.sldprt",))}  # the folder was moved: SolidWorks takes the one beside it
    assert users(known) == [{"file": top, "kind": "assembly", "direct": True, "by_name": True}]
    known = {top: whereused.References((), (files["a_sldprt"],), ("KIT",))}
    assert users(known) == [{"file": top, "kind": "assembly", "direct": False, "via": ["KIT (kept inside top.sldasm)"]}]


def test_a_server_that_is_not_allowed_is_not_asked(tmp_path: Path, monkeypatch):
    """To look a file up on it is to sign in to it, and waits when it is gone."""
    asked, there = [], ["nut.sldprt"]
    listdir, resolve = os.listdir, Path.resolve
    monkeypatch.setattr(whereused.os, "listdir", lambda p: (asked.append(str(p)), there)[1] if str(p).startswith("\\\\") else listdir(p))
    monkeypatch.setattr(Path, "resolve", lambda p, **kw: (asked.append(str(p)), p)[1] if str(p).startswith("\\\\") else resolve(p, **kw))
    top, nut = tmp_path / "top.sldasm", tmp_path / "nut.sldprt"
    nut.write_text("")
    known = {top: whereused.References(tuple(Path(rf"\\server\cad\{n}.sldprt") for n in ("bolt", "nut")))}
    # what is there is not known, so the one beside the assembly is only a maybe
    assert whereused.users(nut, known, whereused.Disk([tmp_path])) == [{"file": top, "kind": "assembly", "direct": True, "ambiguous": True}] and asked == []
    assert whereused.users(nut, known, whereused.Disk([tmp_path, Path("//server/cad")]))[0]["ambiguous"] and len(asked) == 2  # one folder: where it is, and what is in it
    there.clear()
    assert whereused.users(nut, known, whereused.Disk([Path("//server/cad")])) == [{"file": top, "kind": "assembly", "direct": True, "by_name": True}]


def test_a_copied_folder(sw, monkeypatch):
    """v2 was copied from v1: its files still name those of v1, and SolidWorks can take the ones beside them."""
    monkeypatch.setattr(tools_release, "_REFERENCES", {})
    for v in ("v1", "v2"):
        (sw.ws / v).mkdir(parents=True)
        (sw.ws / v / "pin.sldprt").write_text("pin")
        (sw.ws / v / "top.sldasm").write_text(f"top\n{sw.ws / 'v1' / 'pin.sldprt'}")
    (sw.ws / "all.sldasm").write_text(f"all\n{sw.ws / 'v2' / 'top.sldasm'}")
    ask = lambda v: tools_release.release_status(where_used=f"{v}/pin.sldprt")
    maybe = lambda out: {u["file"]: u.get("ambiguous", False) for u in out["used_in"]}
    first, second = ask("v1"), ask("v2")
    assert maybe(first) == {"v1\\top.sldasm": False, "v2\\top.sldasm": True, "all.sldasm": True} and maybe(second) == {"v2\\top.sldasm": True, "all.sldasm": True}
    assert all(any(n.startswith("ambiguous: ") for n in out["notes"]) for out in (first, second))
    # what is open tells which one it took
    sw.docs = [Doc(sw.ws / "v2" / "top.sldasm", 2), Doc(sw.ws / "v2" / "pin.sldprt")]
    assert maybe(ask("v1")) == {"v1\\top.sldasm": False} and maybe(ask("v2")) == {"v2\\top.sldasm": False, "all.sldasm": False}


def test_a_workspace_on_a_drive_that_stands_for_another_place(sw, monkeypatch, tmp_path: Path):
    """The allowed folders are the real ones, and files saved through the drive (here a junction) name each other by it."""
    monkeypatch.setattr(tools_release, "_REFERENCES", {})
    (tmp_path / "share").mkdir()
    ws = tmp_path / "Z"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(ws), str(tmp_path / "share")], check=True, capture_output=True)
    registry.configure(Settings(workspace=ws, audit_enabled=False))
    (ws / "pin.sldprt").write_text("pin")
    for n in ("top.sldasm", "pin.slddrw"):
        (ws / n).write_text(f"{n}\n{ws / 'pin.sldprt'}")
    ask = lambda what: [u["file"] for u in tools_release.release_status(where_used=what)["used_in"]]
    assert ask("pin.sldprt") == ["top.sldasm", "pin.slddrw"]
    sw.docs = [Doc(ws / "pin.sldprt", PartNo="P-7")]
    assert ask("P-7") == ["top.sldasm", "pin.slddrw"]


def test_where_a_part_is_used(kit, sw, monkeypatch):
    monkeypatch.setattr(tools_release, "_REFERENCES", {})
    sw.docs = []
    ask = lambda what: tools_release.release_status(where_used=what)
    out = ask("pin.sldprt")
    assert out["file"] == "pin.sldprt" and out["scanned"] == 5 and out["released_in"] == [] and len(out["notes"]) == 1 and "Only files in the allowed folders" in out["notes"][0]
    assert [(r["file"], r["direct"], r.get("via")) for r in out["used_in"]] == [("sub.sldasm", True, None), ("top.sldasm", True, ["sub.sldasm"]), ("pin.slddrw", True, None)]
    assert ask("block")["used_in"][0]["file"] == "top.sldasm" and ask(kit.pin.path)["used_in"] == out["used_in"]
    with pytest.raises(SwError, match="No file for 'P-1' was found"):  # nothing is open and nothing released
        ask("P-1")
    sw.docs = [kit.top, kit.sub, kit.pin, kit.block, kit.drawing]
    assert ask("P-1")["used_in"] == out["used_in"]
    with pytest.raises(SwError, match="goes alone"):
        tools_release.release_status("P-1", where_used="P-1")
    (kit.ws / "old").mkdir()
    (kit.ws / "old" / "pin.sldprt").write_text("")
    with pytest.raises(SwError, match="means several files"):
        ask("pin.sldprt")


def test_released_assemblies_that_hold_a_part(kit, sw, monkeypatch):
    monkeypatch.setattr(tools_release, "_REFERENCES", {})
    kit.release("A", ALL)
    kit.release("B")
    kit.pin.Save3()
    kit.release("C", {"P-1": "B"})
    held = tools_release.release_status(where_used="P-1")
    assert held["file"] == "pin.sldprt" and not any("releases" in r["file"] for r in held["used_in"])
    assert held["released_in"] == [{"part_no": "S-1", "revision": "A", "holds": "P-1 A", "now_at": "B"},
                                   {"part_no": "A-1", "revision": "C", "holds": "P-1 B", "earlier": ["A", "B"]}]
    tools_release.release("D", "x", "QA", exports=["step"])  # does not say what it is made of
    held = tools_release.release_status(where_used="P-1")
    assert held["released_in"][1]["last_release"] == "D" and held["released_without_component_list"] == ["A-1 D"]
    # its number stays when the file gets another name; a drawing has that number too, but nothing holds it
    new = kit.ws / "P-1.sldprt"
    for d in (kit.sub, kit.top, kit.drawing):
        Path(d.path).write_text(Path(d.path).read_text().replace(kit.pin.path, str(new)))
    Path(kit.pin.path).rename(new)
    sw.docs = []
    renamed = tools_release.release_status(where_used="P-1")
    assert renamed["file"] == "P-1.sldprt" and renamed["released_in"] == held["released_in"]
    assert tools_release.release_status(where_used="pin.slddrw")["released_in"] == []


def test_the_number_of_an_assembly_that_was_issued_with_its_files(kit, monkeypatch):
    monkeypatch.setattr(tools_release, "_REFERENCES", {})
    kit.alone(kit.top, components="pack")  # the copies are logged under its number
    tools_release.SW.docs = []
    assert tools_release.release_status(where_used="A-1")["file"] == "top.sldasm"


def test_sub_assemblies_kept_inside_are_named(kit, sw, monkeypatch):
    """SolidWorks lists KIT^top.sldasm, but not what it uses: that is no answer 'not used'."""
    monkeypatch.setattr(tools_release, "_REFERENCES", {})
    sw.docs = []
    Path(kit.top.path).write_text("C:\\Temp\\KIT^top.sldasm")
    (kit.ws / "empty.sldasm").write_text("")
    out = tools_release.release_status(where_used="block.sldprt")
    assert out["used_in"] == [] and out["not_looked_into"] == {"top.sldasm": ["KIT"]} and out["without_references"] == ["empty.sldasm"]
    assert any("Open the assembly" in n for n in out["notes"])
    # an open assembly has a tree to look in
    kit.top.components = [types.SimpleNamespace(**(vars(component("KIT^top-1", None, path="C:\\Temp\\KIT^top.sldasm")) | {"IsVirtual": True})), component("KIT^top-1/block-1", kit.block)]
    sw.docs = [kit.top]
    out = tools_release.release_status(where_used="block.sldprt")
    assert out["used_in"] == [{"file": "top.sldasm", "kind": "assembly", "direct": False, "via": ["KIT (kept inside top.sldasm)"]}] and "not_looked_into" not in out


# ------------------------------------------------------------------------------------------ tolerances in files


def _edrawings(path: Path, *categories: int, entry="Data/eModel", size=2000) -> Path:
    """An eDrawings file as SolidWorks writes it: a zip archive with a zlib stream behind the header of the model."""
    text = b";; shape " * (size // 9) + b"".join(b"(annotdimcategory=%d)" % c for c in categories)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", "x" * 5000)
        z.writestr(entry, b";; HSF V20.90 ".ljust(48) + zlib.compress(text))
    return path


def test_annotations_in_an_edrawings_file(tmp_path: Path):
    look = lambda *a, **kw: pmi.in_edrawings(_edrawings(tmp_path / "x.eprt", *a, **kw))
    assert look(3, 3) is True and look(2, 2) is False and look() is False  # 2: a dimension of a feature
    assert look(2, 4) is True and look(2, 0) is False  # a datum put on by itself, and a note
    assert look(3, entry="other") is None  # another layout: no answer, not a no
    (tmp_path / "bad.eprt").write_text("no archive")
    assert pmi.in_edrawings(tmp_path / "bad.eprt") is None and pmi.in_edrawings(tmp_path / "none.eprt") is None


def test_annotations_in_a_step_file():
    assert pmi.in_step("#12=DATUM_FEATURE('A','',#3,.T.);") and pmi.in_step("#1=TESSELLATED_ANNOTATION_OCCURRENCE('',(),#2);")
    assert not pmi.in_step("#1=MANIFOLD_SOLID_BREP('BOSS_DATUM_FEATURES',#2);#2=PRESENTATION_STYLE_ASSIGNMENT((#3));")


def _annotation(kind: int, name: str, visible=1):
    return types.SimpleNamespace(GetType=lambda: kind, GetName=lambda: name, Visible=visible)


@pytest.fixture
def annotated(sw):
    """A part with a datum, a frame and a dimension of its own beside those of its features."""
    part = Doc(sw.ws / "brk.sldprt")
    part.GetAnnotations = lambda: [_annotation(2, "DetailItem1"), _annotation(5, "DetailItem2"), _annotation(4, "D1"), _annotation(4, "D12"), _annotation(4, "TXD1"), _annotation(6, "note")]
    return part


def test_a_step_file_without_the_tolerances_of_its_model_is_told(sw, annotated, tmp_path: Path):
    said = pmi.left_out(annotated, "AP214")
    assert said.startswith("The datums, tolerances and other annotations of brk.sldprt (3) are not in this file") and "AP214" in said and "(.eprt)" in said
    plain, top = Doc(sw.ws / "pin.sldprt"), Doc(sw.ws / "top.sldasm", 2)
    top.components = [component("brk-1", annotated), component("brk-2", annotated), component("pin-1", plain)]
    assert pmi.carried(top) == {"brk.sldprt": 3} and "annotations of brk.sldprt (3) are not" in pmi.left_out(top, "AP203") and "(an .eprt of each part, as an .easm has only" in pmi.left_out(top, "AP203")
    parts = "tolerances and other annotations of brk.sldprt (3) are not in this file, which has only those of the assembly itself"
    assert parts in pmi.shown(top, _edrawings(tmp_path / "x.easm", 2))["pmi_parts"] and "pmi" not in pmi.shown(top, tmp_path / "x.easm")
    top.GetAnnotations = lambda: [_annotation(2, "DetailItem1")]
    assert pmi.shown(top, _edrawings(tmp_path / "x.easm", 3))["pmi"] == "present" and parts in pmi.shown(top, tmp_path / "x.easm")["pmi_parts"]
    assert "could not be read back" in pmi.shown(top, _edrawings(tmp_path / "y.easm", 2))["pmi_note"]
    top.components = top.components[2:]
    assert pmi.shown(top, tmp_path / "x.easm") == {"pmi": "present"} and "(.easm)" in pmi.left_out(top, "AP203")
    assert pmi.left_out(plain, "AP214") is None and pmi.shown(plain, tmp_path / "x.eprt") == {}
    assert pmi.shown(annotated, _edrawings(tmp_path / "x.eprt", 3)) == {"pmi": "present"}
    assert pmi.shown(annotated, _edrawings(tmp_path / "x.eprt", 2))["pmi"] == "not confirmed"
    file = _edrawings(tmp_path / "x.eprt", 2, 1)  # with a reference dimension
    dimensions = [_annotation(4, "D1"), _annotation(4, "RD1")]
    annotated.GetAnnotations = lambda: dimensions
    assert pmi.shown(annotated, file) == {"pmi": "present"} and pmi.shown(annotated, _edrawings(tmp_path / "y.eprt", 2))["pmi"] == "not confirmed"
    annotated.GetAnnotations = lambda: [*dimensions, _annotation(5, "DetailItem1")]
    assert pmi.shown(annotated, file)["pmi"] == "not confirmed"  # the frame is not in it
    frames = [_annotation(5, f"DetailItem{n}", 3) for n in (2, 3)]
    annotated.GetAnnotations = lambda: [_annotation(7, "DetailItem1"), *frames]
    out = pmi.shown(annotated, _edrawings(tmp_path / "x.eprt", 4))
    assert out["pmi"] == "present" and "Hidden in the model, and so not in this file: feature control frame (DetailItem2), feature control frame (DetailItem3)." in out["pmi_note"]
    annotated.GetAnnotations = lambda: frames
    out = pmi.shown(annotated, tmp_path / "x.eprt")
    assert out["pmi"] == "hidden" and "not in this file" in out["pmi_note"] and "Open it in eDrawings" not in out["pmi_note"]
    annotated.GetAnnotations = lambda: 1 / 0  # a count that fails does not spoil an export that is done
    assert pmi.left_out(annotated, "AP214") is None and pmi.shown(annotated, tmp_path / "x.eprt") == {}


def _on_sheet(kind, tolerance=0, visible=1):
    dimension = types.SimpleNamespace(Tolerance=types.SimpleNamespace(Type=tolerance))
    return types.SimpleNamespace(GetType=lambda: kind, Visible=visible, GetSpecificAnnotation=lambda: types.SimpleNamespace(GetDimension2=lambda i: dimension))


def test_a_release_says_that_the_tolerances_are_missing_unless_something_shows_them(kit, monkeypatch):
    def export(path, step_ap="auto", mesh=None):
        Path(path).write_text("issued")
        return {"file": path, "step_protocol": "AP214", **({"pmi_warning": "The 3 datums are not in this file"} if path.endswith("step") else {"pmi": "present"})}

    monkeypatch.setattr(tools_release, "export", export)
    ask = lambda rev, *exports: tools_release.release(rev, "x", "QA", exports=list(exports))
    assert ask("A", "step")["warnings"] == ["A-1_A.step: The 3 datums are not in this file"]
    done = ask("B", "step", "eprt")
    assert "warnings" not in done and [f["file"] for f in done["files"]] == ["top.sldasm", "A-1_B.step", "A-1_B.easm"] and done["files"][2]["pmi"] == "present"
    # a drawing goes out as well: it may show them, and need not
    shown = []
    kit.drawing.GetViews = lambda: [(types.SimpleNamespace(GetAnnotations=lambda: None),
                                     types.SimpleNamespace(GetAnnotations=lambda: shown, ReferencedDocument=kit.pin, ReferencedConfiguration="Default"))]
    said = lambda: [w for w in kit.alone(kit.pin, f"R{len(kit.logged())}", exports=["step", "pdf"], drawing=kit.drawing.path).get("warnings", []) if "datums" in w]
    for shown[:], told in (([_on_sheet(6), _on_sheet(4), _on_sheet(4, 1), _on_sheet(5, visible=3)], True), ([_on_sheet(4), _on_sheet(4, 2)], False), ([_on_sheet(5)], False)):
        assert [w.endswith("The drawing that goes out shows no datum, tolerance or finish: put them on it, or add 'eprt' to exports.") for w in said()] == [True] * told
    shown[:] = [None]
    assert said()[0].endswith("Whether the drawing shows them could not be read.")
    # those of its parts are on the drawings of these, when the parts are released too
    drawing = kit.draw("top", of=kit.top)
    ask = lambda rev, **kw: [w for w in kit.alone(kit.top, rev, exports=["step", "pdf"], drawing=drawing.path, **kw).get("warnings", []) if "datums" in w]
    assert len(ask("C")) == 1 and ask("D", components="check", standard_parts=["*"]) == []
    kit.top.GetAnnotations = lambda: [_annotation(2, "DetailItem1")]
    assert len(ask("E", components="check", standard_parts=["*"])) == 1


def test_an_assembly_goes_out_with_the_tolerances_of_its_parts(kit, monkeypatch):
    """Its .easm has only its own; those of the pin are in the .eprt that the same release issues, those of a standard part in none."""
    def export(path, step_ap="auto", mesh=None):
        Path(path).write_text("issued")
        return {"file": path, **pmi.shown(tools_release.SW.activated[-1], Path(path))}

    monkeypatch.setattr(tools_release, "export", export)
    monkeypatch.setattr(pmi, "in_edrawings", lambda path, *kinds: path.name != "A-1_C.easm")
    kit.pin.GetAnnotations = kit.block.GetAnnotations = lambda: [_annotation(2, "DetailItem1")]
    said = lambda who, file: (f"{file}: The datums, tolerances and other annotations of {who} are not in this file, which has only those of the assembly itself. "
                              "Export these parts to .eprt as well.")
    everything = "block.sldprt (1), pin.sldprt (1)"
    assert tools_release.release("A", "x", "QA", exports=["eprt"])["warnings"] == [said(everything, "A-1_A.easm")]  # which releases no part
    done = kit.release("B", {"P-1": "A", "S-1": "A"}, exports=["eprt"], standard_parts=["block*"])
    assert done["warnings"] == [said("block.sldprt (1)", "A-1_B.easm")] and "P-1_A.eprt" in str(done["released"]), done
    kit.top.GetAnnotations = lambda: [_annotation(5, "DetailItem1")]
    own = "A-1_C.easm: The model has annotations (1), but whether they are in this file could not be read back. Open it in eDrawings before it goes out."
    assert tools_release.release("C", "x", "QA", exports=["eprt"], components="check", standard_parts=["block*"])["warnings"] == [own, said("block.sldprt (1)", "A-1_C.easm")]


def test_the_tolerances_of_a_part_kept_inside_the_assembly(kit, sw, monkeypatch):
    """It has no release and no .eprt of its own, so nothing that goes out has them. The datum of the assembly itself is in the .easm."""
    def export(path, step_ap="auto", mesh=None):
        Path(path).write_text("issued")
        model = tools_release.SW.activated[-1]
        return {"file": path, **({"pmi_warning": said} if path.endswith("step") and (said := pmi.left_out(model, "AP214")) else pmi.shown(model, Path(path)) if path.endswith("m") else {})}

    monkeypatch.setattr(tools_release, "export", export)
    monkeypatch.setattr(pmi, "in_edrawings", lambda path, *kinds: True)
    datum = lambda: [_annotation(2, "DetailItem1")]
    shim = Doc(sw.ws / "Shim^top.sldprt")
    inside = component("Shim^top-1", shim)
    shim.levels["Default"], inside.IsVirtual = Properties(), True
    kit.pin.GetAnnotations = shim.GetAnnotations = kit.top.GetAnnotations = datum
    kit.top.components.append(inside)
    drawing = kit.draw("top", of=kit.top)
    check = lambda rev, given, **kw: tools_release.release(rev, "FIRST", "QA", components="check", **kw)
    for n, (release, given) in enumerate(((kit.release, ALL), (check, None))):
        kit.top.GetAnnotations = datum
        told = [w for w in release("AC"[n], given, exports=["eprt"], drawing=drawing.path)["warnings"] if "not in this file" in w]
        assert len(told) == 1 and "annotations of Shim^top.sldprt (1) are not in this file" in told[0] and "subassembly(action='save_out')" in told[0], told
        kit.top.GetAnnotations = lambda: []  # and a STEP file with a drawing that shows none of them
        told = [w for w in release("BD"[n], None, exports=["step", "pdf"], drawing=drawing.path)["warnings"] if "not in this file" in w]
        assert len(told) == 1 and "Shim^top.sldprt (1)" in told[0] and told[0].endswith("or finish: put them on it."), told  # 'eprt' would not help


BLOCK = [{"name": "Datum11@Plane1(A)", "kind": "Datum", "label": "A"}, {"name": "Flatness1@Plane1", "kind": "Flatness", "tolerance": 0.0508},
         {"name": "DistanceBetween1@Plane5(12)", "kind": "DistanceBetween", "nominal": 12.0, "plus": 0.127, "minus": -0.127, "unit": "mm"},
         {"name": "Position1@Hole Pattern1", "kind": "Position", "tolerance": 0.5, "lower": 0.2},
         {"name": "CounterSinkAngle1@CSK Hole1(82)", "kind": "CounterSinkAngle", "nominal": 82.0, "plus": 1.0, "minus": 0.0, "unit": "deg"}]
MORE = {"Position1@Hole Pattern1": {"datums": "A | B(M)", "modifiers": "Ø(M)"}, "DistanceBetween1@Plane5(12)": {"from": "Plane1"}}


def test_the_rows_of_an_inspection():
    assert [r[:8] for r in pmi.characteristics(BLOCK, MORE)] == [
        [1, "Plane1", "Datum", "A", None, None, None, None],
        [2, "Plane1", "Flatness", None, None, None, 0.0508, "mm"],
        [3, "Plane1 to Plane5", "Distance between", None, 12.0, 11.873, 12.127, "mm"],
        [4, "Hole Pattern1", "Position Ø(M)", "A | B(M)", None, None, 0.5, "mm"],
        [5, "Hole Pattern1", "Position Ø(M), lower segment", None, None, None, 0.2, "mm"],
        [6, "CSK Hole1", "Counter sink angle", None, 82.0, 82.0, 83.0, "deg"]]


class Xpert:
    """A DimXpert annotation; the interfaces it has are the ones whose members were given. `frame` is what its frame shows:
    the values and the symbols. As in SolidWorks the tolerance itself counts no datums."""

    GetPrimaryDatumCount = GetSecondaryDatumCount = GetTertiaryDatumCount = lambda self: 0
    GetPrimaryDatums = GetSecondaryDatums = GetTertiaryDatums = lambda self: None

    def __init__(self, name, *interfaces, frame=None, **members):
        self.Name, self.interfaces = name, interfaces
        self.shown = _annotation(5, "DetailItem2")
        if frame:
            self.shown.GetSpecificAnnotation = lambda: types.SimpleNamespace(GetFrameValues=lambda n: frame[0], GetFrameSymbols3=lambda n: frame[1])
        self.__dict__.update(members)

    def GetDisplayEntity(self):
        return self.shown


def test_the_list_is_written(sw, annotated, tmp_path: Path):
    sw.try_cast = lambda obj, iface: obj if iface in getattr(obj, "interfaces", ()) else None
    vars(sw.C).update(swDimXpertMCM_LMC=1, swDimXpertMCM_MMC=2, swDimXpertPositionZoneType_CylindricalPosition=2, swDimXpertStraightnessZoneType_Cylindrical=1, swDimXpertOrientationZoneType_Cylindrical=1)
    pos = Xpert("Position1@Hole Pattern1", "IDimXpertTolerance", "IDimXpertPositionTolerance", "IDimXpertCompositePositionTolerance", ZoneType=2, Modifier=2,
                PrimaryInLowerTier=True, SecondaryInLowerTier=False, TertiaryInLowerTier=True,
                frame=(("0.5", "", "A-B", "C", ""), ("<GTOL-POSI>", "<MOD-MMC>", "", "", "<MOD-MMC>", "")))
    dist = Xpert("DistanceBetween1@Plane5(12)", "IDimXpertDistanceBetweenDimTol", GetOriginFeature=lambda feature, usage: (True, types.SimpleNamespace(Name="Plane1"), 1))
    part = types.SimpleNamespace(GetAnnotations=lambda: [pos, dist, Xpert("Flatness1@Plane1", "IDimXpertTolerance")])  # the last one answers nothing
    out = pmi.write_list(annotated, part, BLOCK, tmp_path / "c.csv", "")
    text = (tmp_path / "c.csv").read_bytes()
    assert text.startswith(b"\xef\xbb\xbfNo.,feature,") and text.decode("utf-8-sig").splitlines()[3:6] == [
        "3,Plane1 to Plane5,Distance between,,12.0,11.873,12.127,mm,,", "4,Hole Pattern1,Position Ø(M),A-B | C(M),,,0.5,mm,,",
        '5,Hole Pattern1,"Position Ø(M), lower segment",A-B,,,0.2,mm,,']
    assert out["characteristics"] == 6 and out["datums_not_read"] == ["Flatness1@Plane1"] and out["not_listed"] == ["DetailItem1", "TXD1"] and "Add them" in out["note"]
    assert out["rows"][0] == {"No.": 1, "feature": "Plane1", "type": "Datum", "datum references": "A"}
    assert pmi.write_list(annotated, part, BLOCK, tmp_path / "c.csv", "ITAR")["marking"] == "ITAR"
    assert (tmp_path / "c.csv").read_text("utf-8-sig").splitlines()[1] == "1,Plane1,Datum,A,,,,,,,ITAR"
    pmi.write_list(annotated, part, BLOCK, tmp_path / "c.xlsx", "ITAR")
    with zipfile.ZipFile(tmp_path / "c.xlsx") as z:
        sheet = z.read("xl/worksheets/sheet1.xml").decode()
    assert "Characteristics of brk, configuration Default - ITAR" in sheet and "<v>11.873</v>" in sheet and "gauge" in sheet
    assert pmi.write_list(annotated, part, [{"name": "CounterBore1@Hole2", "kind": "CounterBore"}], tmp_path / "e.csv", "")["without_values"] == ["CounterBore1@Hole2"]
    with pytest.raises(SwError, match="no DimXpert scheme"):
        pmi.write_list(annotated, part, [], tmp_path / "d.csv", "")


# ------------------------------------------------------------------------------------------ a new revision of an import


OWN = (100, 0, 5.5), (60, 0, 5)  # the hole and the boss on the plate: x, z and radius


class ImportedFace:
    """The top of a plate or the bore 8 x 15 in its end, as an import brings it. The top is 80 wide and runs along x from start to
    length, up a slope of tilt degrees. Discs are gone from it, as in SolidWorks where a feature cuts or covers a face: the middle of
    a hole is its radius away from the face. The bores are those of the import."""

    def __init__(self, height=None, length=None, gone=OWN, start=0, tilt=0.0, middle=30, bores=()):
        self.height, self.start, self.length, self.own, self.gone = height, start, length, gone, (*gone, *bores)
        t = math.radians(tilt)
        self.along, self.Normal = (math.cos(t), math.sin(t), 0.0), (-math.sin(t), math.cos(t), 0.0) if height else None
        self.info = {"type": "plane", "normal": relink.g._vec(self.Normal), "point": relink.g._pt(self.at(middle, 0))} if height else {
            "type": "cylinder", "radius": 4.0, "axis": [1, 0, 0], "hole": True, "point": [7.5, 14, 0]}
        self.info["feature"] = "motor.step<1>"

    def at(self, u, z):
        return [u * self.along[0] / 1000, (self.height + u * self.along[1]) / 1000, z / 1000]

    def GetSurface(self):
        return types.SimpleNamespace(IsPlane=lambda: self.height is not None)

    def GetFeature(self):
        return types.SimpleNamespace(Name=self.info["feature"])

    def walls(self):
        """The faces of the features of one's own, as far as they meet this one."""
        def closest(a, b, r, x, y, z):
            u, v = self.on(x, y, z)
            d = math.dist((u, v), (a, b)) or 1
            return *self.at(a + r * (u - a) / d, b + r * (v - b) / d), 0, 0

        return [types.SimpleNamespace(GetFeature=lambda: types.SimpleNamespace(Name="own"), GetSurface=lambda: types.SimpleNamespace(IsPlane=lambda: False), info={"type": "cylinder", "feature": "own"},
                                      GetClosestPointOn=lambda *p, d=d: closest(*d, *p)) for d in self.own if self.height]

    def on(self, x, y, z):
        return 1000 * x * self.along[0] + (1000 * y - self.height) * self.along[1], 1000 * z

    def has(self, u, z):
        return self.start - 1e-9 <= u <= self.length + 1e-9 and abs(z) < 40 + 1e-9 and all(math.dist((u, z), (a, b)) > r - 1e-9 for a, b, r in self.gone)

    def GetClosestPointOn(self, x, y, z):
        if not self.height:
            return min(x, 0.015), 0.014, 0.0, 0, 0
        p = self.on(x, y, z)
        near = [(min(max(p[0], self.start), self.length), min(max(p[1], -40), 40))]
        for a, b, r in self.gone:
            d = math.dist(p, (a, b))
            near += [(a + r * (p[0] - a) / d, b + r * (p[1] - b) / d)] if d else []
            near += [(a + r * math.cos(t), b + r * math.sin(t)) for t in range(7)]  # one is there also when others are in another disc
            near += [(end, b + side * math.sqrt(r * r - (end - a) ** 2)) for end in (self.start, self.length) if abs(end - a) < r for side in (-1, 1)]
        return *self.at(*min((q for q in near if self.has(*q)), key=lambda q: math.dist(p, q))), 0, 0

    def GetTessTriangles(self, metres):
        a, b, c, d = (self.at(u, z) for u, z in ((self.start, -40), (self.length, -40), (self.length, 40), (self.start, 40)))
        return a + b + c + a + c + d

    def Select4(self, append, data):
        self.selected = append
        return True


class Cut(ImportedFace):
    """The top with a rectangle gone from it, x from a0 to a1 and z from b0 to b1, which may run over the end of the plate: what a
    boss covers with the fillet round its foot, or a pocket with the chamfer of its mouth."""

    def __init__(self, length, *box):
        super().__init__(20, length, gone=())
        self.box = box

    def edges(self):
        a0, a1, b0, b1 = self.box
        end = min(a1, self.length)
        return [*([((a0, b0), (a0, b1))] if a0 < self.length else []), *([((a1, b0), (a1, b1))] if a1 <= self.length else []), *(((a0, b), (end, b)) for b in (b0, b1) if a0 < end and abs(b) < 40)]

    def beside(self, x, y, z):
        """The nearest place on what bounds the rectangle."""
        p = self.on(x, y, z)
        return min((tuple(min(max(p[i], a[i]), b[i]) for i in (0, 1)) for a, b in self.edges()), key=lambda q: math.dist(p, q), default=(1e6, 1e6))

    def GetClosestPointOn(self, x, y, z):
        u, v = self.on(x, y, z)
        a0, a1, b0, b1 = self.box
        near = min(max(u, 0), self.length), min(max(v, -40), 40)
        q = self.beside(x, y, z) if a0 < near[0] < a1 and b0 < near[1] < b1 else near
        return *self.at(q[0], min(max(q[1], -40), 40)), 0, 0

    def walls(self):
        return [types.SimpleNamespace(GetFeature=lambda: types.SimpleNamespace(Name="own"), GetSurface=lambda: types.SimpleNamespace(IsPlane=lambda: False), info={"type": "cylinder", "feature": "own"},
                                      GetClosestPointOn=lambda *p: (*self.at(*self.beside(*p)), 0, 0))]


@pytest.fixture
def bought(sw, monkeypatch):
    """A saved part with an import that is linked to motor.step: a plate 120 long and 20 high with a bore in its end. On its
    top are a hole and a boss of one's own; there is an old warning, too. b.save puts one of the revisions into the file, and
    reading it makes all its faces anew, so that whatever is on them hangs."""
    for module in (relink, tools_sketch):
        monkeypatch.setattr(module, "SW", sw)
    shapes = {"A": (1000.0, lambda: [ImportedFace(20, 120), ImportedFace()]), "B": (1100.0, lambda: [ImportedFace(20, 120)]), "short": (500.0, lambda: [ImportedFace(20, 80)]),
              "thick": (1300.0, lambda: [ImportedFace(26, 120)]), "noise": None}
    vars(sw.C).update(swMultiCAD_Enable3DInterconnect=691, swImportNeutralAnalyticalConversion=769, swSelFACES=2, swThisConfiguration=1, swSketchLINE=0, swSketchARC=1, swSketchELLIPSE=2, swSketchTEXT=4)
    part = Doc(sw.ws / "bracket.sldprt")
    Path(part.path).write_text("")
    b = types.SimpleNamespace(part=part, linked=True, toggles={691: False, 769: False}, during=[], reopened=0, users=[], uses=["motor.step"], file=sw.ws / "motor.step", chosen=[], errors={},
                              shapes=shapes, landed=lambda sketch: None, suppressed=set(), more=[], bosses=set())

    def segment(aid, *points):
        """A line by its two ends, an arc by its centre and its ends counterclockwise, a circle by its centre and radius, a text by its place."""
        *points, r = points if isinstance(points[-1], (int, float)) else (*points, math.dist(*points[:2]) if len(points) > 1 else None)
        at = [types.SimpleNamespace(X=x / 1000, Y=y / 1000, Z=0.0) for x, y in points]
        return types.SimpleNamespace(ConstructionGeometry=aid, GetType=lambda: 4 if r is None else 0 if len(at) == 2 else 1, IsCircle=lambda: len(at) == 1, GetCenterPoint2=lambda: at[0],
                                     GetStartPoint2=lambda: at[-2], GetEndPoint2=lambda: at[-1], GetRadius=lambda: r / 1000, GetRotationDir=lambda: 1, GetCoordinates=lambda: (at[0].X, at[0].Y, 0.0))

    class Sketch:
        """Its x runs along the face and its y to -z, from the end of the plate."""

        def __init__(self, name, owner, *points):
            self.Name, self.owner, self.points, self.on, self.Is3DInterconnectFeature, self.segments = name, owner, points, None, False, []

        def lie_on(self, face):
            (a, c, _), (u, v, _), h = face.along, face.Normal, face.height / 1000
            self.on, self.frame = face, [a, 0, u, c, 0, v, 0, -1, 0, -h * c, 0, -h * v, 1]

        ModelToSketchTransform = property(lambda self: types.SimpleNamespace(ArrayData=self.frame))
        GetTypeName2 = lambda self: "ProfileFeature"
        GetSpecificFeature2 = lambda self: self
        GetSketchPoints2 = lambda self: [types.SimpleNamespace(X=x / 1000, Y=y / 1000, Z=0.0) for x, y in self.points]
        GetSketchSegments = lambda self: [segment(*s) for s in self.segments]
        GetFirstSubFeature = GetNextSubFeature = lambda self: None
        GetReferenceEntity = lambda self, kind: (self.on, 2) if self.on in b.faces else (None, 0)
        IsSuppressed = lambda self: False  # nor is the sketch of a suppressed feature

        def Select2(self, append, mark):
            b.chosen = [self]
            return True

    b.spot, b.outline = Sketch("Sketch2", "Hole1", (100, 0)), Sketch("Sketch3", "Boss1", (60, 0))
    b.Sketch = Sketch

    def change_plane(where, names):
        b.chosen[0].lie_on(next(f for f in b.faces if getattr(f, "selected", False)))
        b.landed(b.chosen[0])
        return True

    part.Extension.ChangeSketchPlane = change_plane
    part.ClearSelection2 = lambda everything: b.chosen.clear() or [setattr(f, "selected", False) for f in b.faces]
    monkeypatch.setattr(tools_features, "_dispatch_array", lambda objects: objects)
    sw.try_cast = lambda obj, iface: pytest.fail("there is no object to ask") if obj is None else obj
    monkeypatch.setattr(relink.g, "faces", lambda doc: [*b.faces, *(w for f in b.faces for w in f.walls())])
    monkeypatch.setattr(relink.g, "face_info", lambda face, n: face.info)

    def annotation(kind, name, face, label=""):
        a = types.SimpleNamespace(on=face, GetType=lambda: kind, GetName=lambda: name, IsDangling=lambda: a.on not in b.faces, GetAttachedEntities3=lambda: [a.on if a.on in b.faces else None],
                                  GetSpecificAnnotation=lambda: types.SimpleNamespace(GetLabel=lambda: label), SetAttachedEntities=lambda on: setattr(a, "on", on[0]) or True)
        return a

    def as_saved():
        b.loaded, b.faces, part.changed = "A", shapes["A"][1](), False
        for s in (b.spot, b.outline):
            s.lie_on(b.faces[0])
        b.annotations = [annotation(2, "DetailItem1", b.faces[1], "A"), annotation(5, "DetailItem2", b.faces[0]), annotation(4, "D1", None)]

    as_saved()
    b.as_saved = as_saved
    part.GetAnnotations = lambda: b.annotations

    def save(which):
        b.on_disk = which
        b.file.write_text(which)

    def update():
        b.during.append(dict(b.toggles))
        if shapes[b.on_disk]:
            b.loaded, b.faces, part.changed = b.on_disk, shapes[b.on_disk][1](), True
        return True  # also for a file that it cannot read

    b.save = save
    save("A")
    (sw.ws / "motor_b.step").write_text("B")
    none = lambda: None
    feature = types.SimpleNamespace(Name="motor.step<1>", GetImportedFeatureParameters=lambda: pytest.fail("this brings SolidWorks down"), Update3DInterconnectModel=update)

    def tree(doc):
        plain = lambda name, sub=none: types.SimpleNamespace(Name=name, Is3DInterconnectFeature=False, GetTypeName2=lambda: "Feature", GetFirstSubFeature=sub, IsSuppressed=lambda: name in b.suppressed,
                                                              GetDefinition=lambda: types.SimpleNamespace(IsBossFeature=lambda: True, Merge=True) if name in b.bosses else None)
        return [types.SimpleNamespace(**vars(feature), Is3DInterconnectFeature=b.linked, Is3DInterconnectUpdateAvailable=b.on_disk != b.loaded, GetTypeName2=lambda: "MBimport", GetFirstSubFeature=none),
                plain("Sketch9"), plain("Hole1", lambda: b.spot), b.outline, plain("Boss1", lambda: b.outline),
                *(plain(s.owner, lambda s=s: s) for s in b.more)]

    def error(f):
        hangs = {n for s in (b.spot, b.outline) if s.on not in b.faces for n in (s.Name, s.owner)}
        return {"Sketch9": "warning: old", **b.errors}.get(f.Name) or ("warning: Unknown" if f.Name in hangs - b.suppressed else None)

    monkeypatch.setattr(relink.g, "iter_features", tree)
    monkeypatch.setattr(tools_features, "feature_error", error)
    monkeypatch.setattr(tools_features, "_volume", lambda doc: shapes[b.loaded][0])
    monkeypatch.setattr(tools_inspect, "bounding_box", lambda: {"size": [1, 2, 3]})
    monkeypatch.setattr(tools_doc, "_users", lambda path: b.users)
    monkeypatch.setattr(tools_doc, "uses", lambda path, all_levels=True: [sw.ws / f for f in b.uses])

    def reopen(path):
        assert path == part.path and b.closed == path
        as_saved()
        b.reopened += 1

    monkeypatch.setattr(tools_doc, "open_document", reopen)
    sw.app.CloseDoc = lambda path: setattr(b, "closed", path)
    sw.app.GetUserPreferenceToggle, sw.app.SetUserPreferenceToggle = b.toggles.get, b.toggles.__setitem__
    sw.rebuild = lambda doc: True
    sw.docs = [part]

    def read(which=None, feature="Motor.step<1>", path="motor.step", **kw):
        if which:
            save(which)
        return tools_doc.import_file(path, replace=feature, **kw)

    b.read = read
    return b


def test_a_new_revision_is_read_into_the_part(bought, sw):
    """SolidWorks leaves the hole, the boss and the frame without a face; the top is where it was, so they go on it again."""
    bought.annotations = bought.annotations[1:]
    out = bought.read("B")
    assert (out["feature"], out["volume_before_mm3"], out["volume_after_mm3"], out["size_mm"]) == ("motor.step<1>", 1000.0, 1100.0, [1, 2, 3])
    assert out["reattached"] == ["Hole1", "Boss1", "feature control frame (DetailItem2)"] and "broken" not in out
    assert bought.spot.on is bought.outline.on is bought.annotations[0].on is bought.faces[0]
    assert Path(out["file"]) == bought.file and "The volume is the same" not in out["note"] and "What stands under reattached" in out["note"]
    assert bought.during == [{691: True, 769: True}] and bought.toggles == {691: False, 769: False} and bought.reopened == 0
    bought.part.changed = False
    with pytest.raises(SwError, match="motor.step has not changed since 'motor.step<1>' was read from it. Save the new revision over .*motor.step"):
        bought.read()
    assert len(bought.during) == 1 and bought.reopened == 0
    assert bought.read("A")["volume_after_mm3"] == 1000.0


def test_an_import_stays_with_its_file(bought):
    """SolidWorks refuses another file, so the way is told: the new revision under the old name."""
    with pytest.raises(SwError, match=r"'motor.step<1>' is linked to .*motor.step, and SolidWorks takes no other file.*Save motor_b.step over that file.*replace='motor.step<1>'"):
        bought.read(path="motor_b.step")
    bought.uses = ["bracket.sldprt"]
    with pytest.raises(SwError, match="does not say which file 'motor.step<1>' is linked to"):
        bought.read("B")
    assert bought.during == [] and bought.reopened == 0


def test_a_file_that_does_not_fit_is_taken_back(bought):
    bought.annotations = []
    with pytest.raises(SwError, match=r"The new motor.step was not taken into 'Motor.step<1>': these features lose their place or fail: Hole1 \(hangs where it was\)\. "
                                      r"keep_broken=true.*opened again as it was saved\. On disk motor.step is still the new one"):
        bought.read("short")  # the top is there, but not as far as the hole; the old warning is not named
    assert bought.loaded == "A" and bought.reopened == 1 and bought.toggles == {691: False, 769: False}
    with pytest.raises(SwError, match="SolidWorks could not read it. The part was opened again"):
        bought.read("noise")
    with pytest.raises(SwError, match=r"fail: Hole1 \(hangs where it was\), Sketch3 \(hangs where it was\), Boss1 \(hangs where it was\), and these annotations lose the face they were put on: datum A"):
        bought.read("thick")  # nothing follows the top to its new height
    out = bought.read("short", keep_broken=True)
    assert out["broken"] == ["Hole1 (hangs where it was)", "datum A (DetailItem1): lost its face"] and out["reattached"] == ["Boss1", "feature control frame (DetailItem2)"]
    assert "Edit Sketch Plane in SolidWorks" in out["note"] and bought.reopened == 3


def test_a_feature_that_fails_with_the_new_file(bought):
    """A fillet on an edge of the import: SolidWorks finds no edge for it and leaves it out."""
    bought.annotations, bought.errors["Hole1"] = [], "error: old"
    bought.save("B")
    real = relink._put_back
    relink._put_back = lambda *a: bought.errors.update(Boss1="error: Unknown") or real(*a)
    try:
        with pytest.raises(SwError, match=r"or fail: Boss1 \(error: Unknown\)\. keep_broken"):
            bought.read()
    finally:
        relink._put_back = real


def plates(b, *new, old=None):
    """The part holds the plate `old`, and revision B brings these ones. The bore in the end is in both."""
    if old:
        b.shapes["A"] = (1000.0, lambda: [old, ImportedFace()])
        b.as_saved()
    b.shapes["B"] = (1100.0, lambda: [*new, ImportedFace()])


ON_IT = ["Hole1", "Boss1", "datum A (DetailItem1)", "feature control frame (DetailItem2)"]
BEYOND = "reaches beyond the edge of its new face"


@pytest.mark.parametrize("length, why", [(105.5, ""), (105, BEYOND), (96, BEYOND), (94.4, "hangs where it was")])
def test_a_hole_needs_the_new_face_all_round(bought, length, why):
    """The hole is 11 wide at x = 100, so its middle was 5.5 off the face, and is no further off one that ends at 94.5."""
    plates(bought, ImportedFace(20, length))
    if not why:
        assert bought.read("B")["reattached"] == ON_IT
        return
    with pytest.raises(SwError, match=rf"these features lose their place or fail: Hole1 \({why}\)\. keep_broken=true.*opened again as it was saved"):
        bought.read("B")
    bought.more = [bought.Sketch("Sketch1", "Hole1", (10, 0))]  # a second sketch of the hole, which does fit
    bought.more[0].lie_on(bought.faces[0])
    out = bought.read("B", keep_broken=True)
    assert out["broken"] == [f"Hole1 ({why})"] and out["reattached"] == ON_IT[1:] and (bought.spot.on in bought.faces) is (why == BEYOND)


def test_a_sketch_that_runs_over_the_edge_is_put_back(bought):
    """An open slot with a centre line past both ends, and a cut that trims the end without a point on the plate: the new one is 1
    shorter, which takes it away from the points past its edge only."""
    bought.spot.points, bought.outline.points = [(100, -5), (125, -5), (125, 5), (100, 5), (-10, 0), (130, 0)], [(110, -45), (125, -45), (125, 45), (110, 45)]
    plates(bought, ImportedFace(20, 119, gone=()), old=ImportedFace(20, 120, gone=()))
    out = bought.read("B")
    assert out["reattached"] == ON_IT and "broken" not in out
    bought.spot.points, notch = [(120, 0), (130, 0)], [(120, 0, 10)]  # half a hole in the edge: its rim ends straight above and below its middle, at 45 degrees from the other point
    plates(bought, ImportedFace(20, 112, gone=notch), old=ImportedFace(20, 120, gone=notch))
    assert bought.read("B")["reattached"] == ON_IT
    bought.spot.points, slot = [(110, 0)], [(110, 0, 5), (104, 0, 5)]  # the round end of a slot, which has no point where it comes nearest to the edge
    plates(bought, ImportedFace(20, 114, gone=slot), old=ImportedFace(20, 120, gone=slot))
    assert bought.read("B", keep_broken=True)["broken"] == [f"Hole1 ({BEYOND})"]
    bought.as_saved()
    plates(bought, ImportedFace(20, 200, gone=(), start=126))  # another pad in the same plane, and no more of the first
    assert bought.read("B", keep_broken=True)["broken"] == ["Hole1 (hangs where it was)", "Sketch3 (hangs where it was)", "Boss1 (hangs where it was)", f"{ON_IT[3]}: lost its face"]


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("sketched, off, length, held, fits", [
    ((40, 80, -10, 10), 0, 80, 4, True), ((40, 80, -10, 10), 0, 79, 4, False),  # a boss, by its corners
    ((40, 80, -10, 10), 3, 83, 48, True), ((40, 80, -10, 10), 3, 82, 48, None), ((40, 80, -10, 10), 3, 79, 48, False),  # with a fillet of 3 round its foot
    ((110, 125, -5, 5), 0, 119, 4, True), ((110, 125, -5, 5), 1, 119, 14, True), ((110, 125, -5, 5), 1, 112, 14, True),  # an open slot, with a chamfer round its mouth
    ((105, 125, -35, 35), 1, 119, 14, True),  # a wide one, whose end line has its other end straight across
    ((110, 125, -45, 45), 0, 119, 1, True),  # a cut that trims the end: no corner is on the plate
    ((130, 140, -5, 5), 0, 119, 0, True)])  # nothing of it is
def test_an_outline_beside_the_edge_of_the_face(bought, sketched, off, length, held, fits, lost):
    """SolidWorks loses the fillet when it reads the new file. Were it to stay, it would need its place, too (None)."""
    (a0, a1, b0, b1), fits = sketched, lost if fits is None else fits
    corners = [(a0, b0), (a1, b0), (a1, b1), (a0, b1)]
    bought.spot.points, bought.outline.points = [(20, 0)], corners
    bought.outline.segments = [(False, p, q) for p, q in zip(corners, [*corners[1:], corners[0]])]
    box = a0 - off, a1 + off, b0 - off, b1 + off
    plates(bought, Cut(length, *(sketched if lost else box)), old=Cut(120, *box))
    bought.annotations = []
    assert len(relink._on_faces(bought.part, "motor.step<1>")[0]["Sketch3"].held) == held
    out = bought.read("B", keep_broken=True)
    assert out["reattached"] == ON_IT[:1 + fits] and out.get("broken") == (None if fits else [f"Boss1 ({BEYOND})"])
    assert ("beyond the edge of its new face was not checked, or not all round, for Boss1: nothing of" in out["note"]) is (held == 0)


class Dee(ImportedFace):
    """The top with a D gone from it: of a disc round x = 60 what is past `flat`."""

    def __init__(self, length, radius, flat):
        super().__init__(20, length, gone=[(60, 0, radius)])
        self.flat, self.radius = flat, radius

    def has(self, u, z):
        return super().has(u, z) or u <= self.flat + 1e-9 and self.start <= u <= self.length and abs(z) <= 40

    def GetClosestPointOn(self, x, y, z):
        foot = self.at(self.flat, min(max(1000 * z, -self.radius), self.radius))
        return *min((super().GetClosestPointOn(x, y, z)[:3], foot), key=lambda q: math.dist(q, (x, y, z))), 0, 0


@pytest.mark.parametrize("off", [0, 3])  # the width of a fillet round its foot, which SolidWorks loses
@pytest.mark.parametrize("length, fits", [(81, True), (79, False), (65, False)])
@pytest.mark.parametrize("outline", [
    [(False, (60, 0), 20)],  # a round boss, and one that is only round towards the end of the plate, with the middle of its arc on its flat side
    [(False, (60, 0), (60, -20), (60, 20)), (False, (60, 20), (60, -20))]])
def test_a_round_outline_beside_the_edge_of_the_face(bought, outline, length, fits, off):
    bought.spot.points, bought.outline.points, bought.outline.segments = [(20, 0)], [(60, 0), (60, -20), (60, 20)][:4 * len(outline) - 3], outline
    face = lambda length, off: ImportedFace(20, length, gone=[(60, 0, 20 + off)]) if len(outline) == 1 else Dee(length, 20 + off, 60 - off)
    plates(bought, face(length, 0), old=face(120, off))
    bought.annotations = []
    out = bought.read("B", keep_broken=True)
    assert out["reattached"] == ON_IT[:1 + fits] and out.get("broken") == (None if fits else [f"Boss1 ({BEYOND})"]) and "not checked" not in out["note"]


@pytest.mark.parametrize("length, before, fits", [(120, 0, True), (105, 0, False), (120, 5, True), (115, 5, False)])
def test_a_boss_over_the_full_width_that_hangs_in_the_air(bought, length, before, fits):
    """Nothing of the face lies beside its outer line. What hangs over has an underside, which is the boss's own; one that hung over from the start may stay as it was."""
    def plate(length, over):
        face, walls = Cut(length, 100, 130, -50, 50), Cut.walls
        under = types.SimpleNamespace(GetFeature=lambda: types.SimpleNamespace(Name="Boss1"), GetSurface=lambda: types.SimpleNamespace(IsPlane=lambda: True), Normal=(0, -1, 0),
                                      info={"type": "plane", "feature": "Boss1", "normal": [0, -1, 0], "point": [length, 20, 0]}, GetArea=lambda: over * 80e-6, GetClosestPointOn=lambda x, y, z: (length / 1000, 0.02, z, 0, 0))
        face.walls = lambda: [*walls(face), *[under] * (over > 0)]
        return face

    end, old = 120 + before, 120
    corners = [(100, -40), (end, -40), (end, 40), (100, 40)]
    bought.spot.points, bought.outline.points = [(20, 0)], corners
    bought.outline.segments = [(False, p, q) for p, q in zip(corners, [*corners[1:], corners[0]])]
    plates(bought, plate(length, end - length), old=plate(old, before))
    bought.annotations = []
    out = bought.read("B", keep_broken=True)
    assert out["reattached"] == ON_IT[:1 + fits] and out.get("broken") == (None if fits else [f"Boss1 ({BEYOND})"])


def test_an_outline_that_is_not_looked_at_all_round_is_named(bought):
    """A text is known by its place only. What hangs over of a boss is seen whatever its outline."""
    bought.outline.segments = [(False, (60, 0), 5), (False, (60, 0))]
    plates(bought, ImportedFace(20, 119))
    assert "was not checked, or not all round, for Boss1: " in bought.read("B")["note"]
    bought.as_saved()
    bought.bosses = {"Boss1"}
    assert "not checked" not in bought.read("B")["note"]


def test_a_cut_across_the_plate_that_meets_a_new_bore(bought):
    """It trims the end of the plate, so of its line only the middle is on it. What is left on both sides of a new bore will do."""
    corners = [(110, -45), (125, -45), (125, 45), (110, 45)]
    bought.spot.points, bought.outline.points = [(20, 0)], corners
    bought.outline.segments = [(False, p, q) for p, q in zip(corners, [*corners[1:], corners[0]])]
    plates(bought, ImportedFace(20, 119, gone=(), bores=[(110, 0, 6)]), old=ImportedFace(20, 120, gone=()))
    out = bought.read("B")
    assert out["reattached"] == ON_IT and "not checked" not in out["note"]


def test_what_is_no_part_of_a_feature_does_not_count(bought):
    """The hole is placed by a centre line from a bore of the import, which gets wider, to the edge, which comes nearer; the other
    outline has an arc round a point near that edge."""
    old, new = ImportedFace(20, 120, bores=[(20, 0, 6)]), ImportedFace(20, 119, bores=[(20, 0, 7)])
    line, arc = [(20, 0), (120, 0)], [(119.5, 30), (99.5, 30), (119.5 - 200 ** 0.5, 30 - 200 ** 0.5)]
    bought.spot.points, bought.outline.points = [(100, 0), *line], [(60, 0), *arc]
    bought.spot.segments, bought.outline.segments = [(True, *line)], [(False, (60, 0), 5), (False, *arc)]
    plates(bought, new, old=old)
    out = bought.read("B")
    assert out["reattached"] == ON_IT and "broken" not in out
    bought.as_saved()
    bought.spot.segments.append((False, (120, 0), (120, 9)))  # now a corner stands there, too
    bought.outline.segments = [(False, (119.5, 30), 0.4)]
    assert bought.read("B", keep_broken=True)["broken"] == [f"Hole1 ({BEYOND})", f"Boss1 ({BEYOND})"]


def test_faces_beside_each_other_in_one_plane(bought):
    """A hole on each of two pads, from one sketch: a groove that parts them takes nothing away, but one of the pads may go."""
    holes = (100, 0, 5.5), (20, 0, 5.5), (60, 20, 5)
    bought.spot.points, bought.outline.points = [(20, 0), (100, 0)], [(60, 20)]
    left, right = lambda: ImportedFace(20, 40, gone=holes), lambda: ImportedFace(20, 120, gone=holes, start=42)
    plates(bought, left(), right(), old=ImportedFace(20, 120, gone=holes))
    out = bought.read("B")
    assert out["reattached"] == ON_IT and "broken" not in out
    bought.shapes["A"] = (1000.0, lambda: [left(), right(), ImportedFace()])
    bought.as_saved()
    plates(bought, left())
    assert bought.read("B", keep_broken=True)["broken"] == ["Sketch3 (hangs where it was)", "Boss1 (hangs where it was)", f"Hole1 ({BEYOND})"]


def test_a_new_bore_where_a_frame_was_noted(bought):
    """The top is noted by a point 30 from its end, which is in the new bore 20 wide: it is the same face all the same."""
    plates(bought, ImportedFace(20, 120, bores=[(30, 0, 10)], middle=80))
    out = bought.read("B")
    assert out["reattached"] == ON_IT and "broken" not in out and bought.annotations[1].on is bought.faces[0]
    old = relink._noted(ImportedFace(20, 120))
    bought.faces = [ImportedFace(20, 35), ImportedFace(20, 120, start=38)]  # a groove across: the point noted is on the first, more of the others on the second
    assert relink._in_place(None, "motor.step<1>", old, old["spots"]) == (bought.faces, bought.faces[1:])
    bought.as_saved()
    bought.outline.points = [(130, 0)]  # nothing of it is on the plate
    plates(bought, ImportedFace(20, 120), ImportedFace(20, 120))  # nothing says which of the two it was, and only for the hole either will do
    out = bought.read("B", keep_broken=True)
    assert out["broken"] == ["Sketch3 (hangs where it was)", "Boss1 (hangs where it was)", f"{ON_IT[3]}: lost its face"] and out["reattached"] == ["Hole1", ON_IT[2]]


def shifted(sketch):
    sketch.frame[9] -= 0.005


def turned(sketch):
    f, x = sketch.frame, sketch.points[0][0] / 1000
    sketch.frame = [c for k in (0, 3, 6) for c in (f[k + 1], -f[k], f[k + 2])] + [x, x, *f[11:]]  # by 90 degrees, about its point


@pytest.mark.parametrize("landed, why", [(shifted, "moved 5 mm on its new face"), (turned, "turned on its new face")])
def test_a_sketch_that_moves_on_its_new_face_is_told(bought, landed, why):
    plates(bought, ImportedFace(20, 120))
    bought.landed = lambda sketch: landed(sketch) if sketch is bought.spot else None
    with pytest.raises(SwError, match=rf"these features lose their place or fail: Hole1 \({why}\)\. keep_broken=true.*The part was opened again as it was saved"):
        bought.read("B")
    assert bought.reopened == 1 and bought.toggles == {691: False, 769: False}
    out = bought.read("B", keep_broken=True)
    assert out["broken"] == [f"Hole1 ({why})"] and out["reattached"] == ON_IT[1:] and "change its sketch" in out["note"] and bought.reopened == 1


@pytest.mark.parametrize("old, new", [
    (ImportedFace(20, 800, tilt=40, middle=400), ImportedFace(20, 2600, tilt=40, middle=1300)),  # rounded to five places, the normal is 6 um out from the new middle to the hole
    (ImportedFace(20, 120), ImportedFace(20, 120, tilt=2e-4))])  # as another export can have it: 3.5e-6 rad
def test_the_same_plane_told_with_other_numbers(bought, old, new):
    plates(bought, new, old=old)
    out = bought.read("B")
    assert out["reattached"] == ON_IT and "broken" not in out


def test_an_error_of_one_call_is_told_for_its_item(bought):
    plates(bought, ImportedFace(20, 120))
    change = bought.part.Extension.ChangeSketchPlane

    def fails(*a):
        raise pywintypes.com_error(-2147417851, "The server threw an exception.", None, None)

    bought.part.Extension.ChangeSketchPlane = lambda *a: fails() if bought.chosen[0] is bought.spot else change(*a)
    bought.annotations[1].SetAttachedEntities = fails
    out = bought.read("B", keep_broken=True)
    assert out["broken"] == ["Hole1 (hangs where it was: SolidWorks did not put it on the new face)", f"{ON_IT[3]}: lost its face"] and out["reattached"] == ON_IT[1:3]


def test_what_the_tree_does_not_show_is_told(bought):
    """A suppressed feature has no error, and one that had a warning before has the same one now."""
    plates(bought, ImportedFace(20, 80, gone=OWN[1:]), old=ImportedFace(20, 120, gone=OWN[1:]))
    bought.spot.segments = [(True, (20, 0), (100, 0))]  # a construction line to the middle of the hole
    bought.suppressed, bought.more = {"Hole1", "Hole3"}, [bought.Sketch(s, h, (10, 0)) for s, h in (("Sketch7", "Hole3"), ("Sketch8", "Hole3"), ("Sketch1", "Hole1"))]  # for these SolidWorks names no face
    with pytest.raises(SwError, match=r"lose their place or fail: Hole1 \(suppressed, hangs where it was\)\. keep_broken"):
        bought.read("B")
    out = bought.read("B", keep_broken=True)
    assert out["broken"] == ["Hole1 (suppressed, hangs where it was)"] and "did not say before which face they are on: Hole3." in out["note"]
    plates(bought, ImportedFace(20, 120, gone=OWN[1:]))
    bought.as_saved()
    assert "broken" not in (out := bought.read("B")) and out["reattached"] == ON_IT and "face they are on: Hole3." in out["note"]
    plates(bought, ImportedFace(20, 80), old=ImportedFace(20, 120))
    bought.suppressed, bought.errors = set(), {"Hole1": "warning: Unknown", "Sketch2": "warning: Unknown"}
    assert bought.read("B", keep_broken=True)["broken"] == ["Hole1 (hangs where it was)"]


def test_whatever_goes_wrong_after_reading_is_taken_back(bought, monkeypatch):
    plates(bought, ImportedFace(20, 120))
    size, closest = tools_inspect.bounding_box, ImportedFace.GetClosestPointOn
    monkeypatch.setattr(tools_inspect, "bounding_box", lambda: {}["box"])
    with pytest.raises(SwError, match=r"was not taken into 'Motor.step<1>': KeyError: 'box'\. The part was opened again as it was saved"):
        bought.read("B")
    monkeypatch.setattr(tools_inspect, "bounding_box", size)
    monkeypatch.setattr(ImportedFace, "GetClosestPointOn", lambda self, *p: None if bought.loaded == "B" else closest(self, *p))
    with pytest.raises(SwError, match=r"fail: Hole1 \(hangs where it was\).*The part was opened again as it was saved"):
        bought.read()
    assert bought.loaded == "A" and bought.reopened == 2 and bought.toggles == {691: False, 769: False}


def test_the_file_of_one_of_two_imports(bought, sw):
    (sw.ws / "encoder.step").write_text("")
    bought.uses = ["encoder.step", "motor.step"]
    for other in ("encoder.step", "motor_b.step"):
        with pytest.raises(SwError, match=rf"'motor.step<1>' is linked to \S*motor.step, and .*Save {other} over that file.*import_file\(path='\S*motor.step', replace='motor.step<1>'\)"):
            bought.read(path=other)
    assert "The part is linked to" not in bought.read("B", keep_broken=True)["note"]
    bought.as_saved()
    bought.uses = ["encoder.step", "motor_b.step"]  # the import has another name now
    said = r"The part is linked to \S*encoder.step and \S*motor_b.step, and SolidWorks does not say which of them 'motor.step<1>' is read from"
    with pytest.raises(SwError, match=rf"has not changed since.*{said}"):
        bought.read("A", path="encoder.step")
    with pytest.raises(SwError, match=r"import_file\(path=<that file>, replace="):
        bought.read()
    assert re.search(said, bought.read("B", path="encoder.step", keep_broken=True)["note"])


def test_datums_that_lose_their_face_count_as_broken(bought):
    """SolidWorks need not show them in the tree. What only disappeared can have been the old file's own."""
    with pytest.raises(SwError, match=r"these annotations lose the face they were put on: datum A \(DetailItem1\)\. keep_broken=true.*opened again as it was saved"):
        bought.read("B")  # which has no bore
    out = bought.read(keep_broken=True)
    assert out["broken"] == ["datum A (DetailItem1): lost its face"] and "feature control frame (DetailItem2)" in out["reattached"] and "Edit Sketch Plane" not in out["note"]
    bought.part.changed, every = False, bought.annotations
    bought.part.GetAnnotations = lambda: every if bought.loaded == "B" else every[2:]
    out = bought.read("A")
    assert "broken" not in out and "No longer in the part: datum A (DetailItem1), feature control frame (DetailItem2). Put those that were yours" in out["note"]
    bought.part.changed = False
    del every[0].IsDangling
    assert "Whether its datums and tolerances still have their faces could not be read" in bought.read("B")["note"]


@pytest.mark.parametrize("new, same", [
    ({}, True), ({"radius": 4.0004}, True), ({"axis": [-1, 0, 0]}, True), ({"radius": 4.5}, False), ({"hole": False}, False), ({"axis": [0, 1, 0]}, False), ({"type": "cone"}, False)])
def test_which_face_is_like_the_old_one(new, same):
    old = {"type": "cylinder", "radius": 4.0, "axis": [1, 0, 0], "hole": True}
    assert relink._alike(old, old | new) is same
    assert not relink._alike({"type": "plane", "normal": [0, 1, 0]}, {"type": "plane", "normal": [0, -1, 0]})


def test_an_update_needs_a_way_back(bought, sw):
    bought.save("B")
    (sw.ws / "m.x_t").write_text("")
    for ask, said in ((lambda: bought.read(path="m.x_t"), "keeps no link to a .x_t file"), (lambda: bought.read(save_as="x"), "leave one of them out"),
                      (lambda: tools_doc.import_file("motor.step", keep_broken=True), "goes with replace"),
                      (lambda: bought.read(feature="Hole1"), r"'Hole1' is not an import that is linked.*Linked imports in this part: 'motor.step<1>'")):
        with pytest.raises(SwError, match=said):
            ask()
    inside, bought.part.path = bought.part.path, str(sw.ws.parent / "bracket.sldprt")
    with pytest.raises(SwError, match="bracket.sldprt is outside the allowed folders"):
        bought.read()
    bought.part.path = inside
    bought.users = ["top.sldasm"]
    with pytest.raises(SwError, match="top.sldasm uses this part and is open. Close it first"):
        bought.read()
    bought.part.changed = True
    with pytest.raises(SwError, match="Save the part first"):
        bought.read()
    bought.linked = False
    with pytest.raises(SwError, match="This part has none: it was imported without a link"):
        bought.read()
    bought.part.kind = 2
    with pytest.raises(SwError, match="works on the import of a part"):
        bought.read()
    assert bought.during == [] and bought.reopened == 0


def test_an_iges_file_comes_in_with_planes_and_cylinders(sw, monkeypatch):
    """SolidWorks is told to look for them; the option is the user's and is put back, also when the import fails."""
    vars(sw.C).update(swImportNeutralAnalyticalConversion=769, PLANE_TYPE=4001, CYLINDER_TYPE=4002, CONE_TYPE=4003, SPHERE_TYPE=4004, TORUS_TYPE=4005, SREV_TYPE=4010)
    toggles, during = {769: False}, []
    part = Doc(title="m")
    part.GetBodies2 = lambda kind, visible: [1] if kind == 0 else []
    sw.docs, codes, res = [part], [4001] * 6 + [4002, 4006], [(part, 0)]
    sw.app.GetUserPreferenceToggle, sw.app.SetUserPreferenceToggle = toggles.get, toggles.__setitem__
    sw.app.LoadFile4 = lambda *a: (during.append(toggles[769]), res[0])[1]
    monkeypatch.setattr(tools_doc.g, "faces", lambda doc: [types.SimpleNamespace(GetSurface=lambda c=c: types.SimpleNamespace(Identity=lambda: c)) for c in codes])
    monkeypatch.setattr(tools_inspect, "bounding_box", lambda: {"size": [1, 2, 3]})
    monkeypatch.setattr(tools_doc, "doc_summary", lambda d: {})
    for n in ("m.igs", "m.step"):
        (sw.ws / n).write_text("")
    out = tools_doc.import_file("m.igs")
    assert out["faces"] == {"plane": 6, "cylinder": 1, "freeform": 1} and "hint" not in out and during == [True] and toggles == {769: False}
    part.GetBodies2 = lambda kind, visible: [1]
    codes[:] = [4001] * 7 + [4010] * 2
    assert re.search("Beside 1 solid bodies 1 open surface bodies came in.*export\\(path='m.sat'\\)", tools_doc.import_file("m.igs")["hint"])  # both are told
    part.GetBodies2, during[:] = (lambda kind, visible: [1] if kind == 0 else []), [True]
    codes[:] = [4006] * 8
    assert "ask for a STEP or Parasolid file" in tools_doc.import_file("m.igs")["hint"]
    codes[:] = [4001] * 7 + [4010] * 2  # the holes of a file that SolidWorks wrote
    out = tools_doc.import_file("m.igs")
    assert out["faces"] == {"plane": 7, "revolved": 2} and "2 faces came in as surfaces of revolution" in out["hint"] and "export(path='m.sat')" in out["hint"]
    assert not {"faces", "hint"} & set(tools_doc.import_file("m.step")) and during == [True, True, True, False]
    part.GetBodies2 = lambda kind, visible: [1]
    hint = tools_doc.import_file("m.igs")["hint"]
    assert "export(path='m.sat')" in hint and "Beside 1 solid bodies 1 open surface bodies came in" in hint
    part.GetBodies2 = lambda kind, visible: [1] * 5 if kind == 1 else []
    assert "came in as 5 open surface bodies and no solid. knit_surfaces" in tools_doc.import_file("m.step")["hint"]
    monkeypatch.setattr(tools_doc.heal, "repair", lambda doc: (_ for _ in ()).throw(SwError("It could not be put back.")))
    with pytest.raises(SwError, match="put back. The file itself was imported and is open as 'm', not saved"):
        tools_doc.import_file("m.step", repair=True)
    monkeypatch.setattr(tools_doc.heal, "repair", lambda doc: 1 / 0)
    with pytest.raises(SwError, match="division by zero The file itself was imported"):
        tools_doc.import_file("m.step", repair=True)
    res[0] = (None, 3)
    with pytest.raises(SwError, match="could not import m.igs"):
        tools_doc.import_file("m.igs")
    assert toggles == {769: False}
