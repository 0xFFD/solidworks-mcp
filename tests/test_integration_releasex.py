"""Releases of an assembly with its parts, where a file is used, tolerances in exported files and imports that get a new
file, against a real SolidWorks."""

from __future__ import annotations

import csv
import math
import shutil
import subprocess
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run
from test_integration_doc import _revision_rows, block, close_all, raw
from test_integration_gdt import DATUMS, HOLES, plate

from solidworks_mcp import pmi

pytestmark = pytest.mark.integration
needs_solidworks()


async def assembly(c: Session, name: str, *parts: tuple[str, list[float]], **properties) -> None:
    await c.call("new_document", kind="assembly")
    for i, (path, position) in enumerate(parts):
        await c.call("insert_component", path=path, position=position, fix=not i)
    if properties:
        await c.call("custom_properties", set=properties)
    await c.call("save_document", path=name)


def native(folder: Path) -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in folder.glob("*.sld*") if not p.name.startswith("~$")}


def log(folder: Path) -> list[str]:
    with open(folder / "releases" / "release_log.csv", encoding="utf-8-sig", newline="") as f:
        return list(dict.fromkeys(f"{r['part_no']} {r['revision']}" for r in csv.DictReader(f)))


def test_an_assembly_is_released_with_its_parts(tmp_path: Path):
    """top holds sub and block, sub holds pin, the pin has a drawing: they are released from the bottom up, and the next
    time only what changed is."""
    what = dict(description="FIRST", approved_by="QA", exports=["step", "pdf"], step_ap="214", components="release")

    async def body(c: Session):
        volume = {}
        try:
            for name, size in (("pin", 10), ("block", 40)):
                await block(c, size, size, 5)
                volume[name] = (await c.call("mass_properties"))["volume_mm3"]
                await c.call("custom_properties", set={"PartNo": f"{name.upper()}-1"})
                await c.call("save_document", path=f"{name}.sldprt")
                if name == "pin":
                    await c.call("create_drawing", sheet="A4", isometric=False, save_as="pin.slddrw")
                    await c.call("close_document")
                await c.call("close_document", name=f"{name}.sldprt")
            await assembly(c, "sub.sldasm", ("pin.sldprt", [0, 0, 0]), PartNo="SUB-1")
            await c.call("close_document")
            await assembly(c, "top.sldasm", ("block.sldprt", [0, 0, 0]), ("sub.sldasm", [60, 0, 0]), PartNo="TOP-1")
            await c.call("create_drawing", sheet="A4", isometric=False, annotations=False, save_as="top.slddrw")
            await c.call("activate_document", name="top.sldasm")
            before = native(tmp_path)
            plan = await c.call("release", revision="A", drawing="top.slddrw", dry_run=True, **what)
            assert plan["suggested_revisions"] == {"PIN-1": "A", "BLOCK-1": "A", "SUB-1": "A"} and len(plan["problems"]) == 3, plan
            assert [(p["file"].lower(), p["exports"]) for p in plan["plan"]] == [("pin.sldprt", ["step", "pdf"]), ("block.sldprt", ["step"]), ("sub.sldasm", ["step"])]
            assert native(tmp_path) == before and not (tmp_path / "releases").exists()
            done = await c.call("release", revision="A", drawing="top.slddrw", component_revisions=plan["suggested_revisions"], **what)
            assert log(tmp_path) == ["PIN-1 A", "BLOCK-1 A", "SUB-1 A", "TOP-1 A"], done
            assert {p.name for p in (tmp_path / "releases" / "PIN-1" / "A").iterdir()} >= {"PIN-1_A.step", "PIN-1_A.pdf", "manifest.json"}
            assert (await c.call("release_status", part_no="*"))["ok"] is True
            assert (await c.call("release_status"))["active"]["part_no"] == "TOP-1"  # the assembly is the active document again
            for name in ("pin", "block"):  # the files hold the part they are named after
                await c.call("import_file", path=str(tmp_path / "releases" / f"{name.upper()}-1" / "A" / f"{name.upper()}-1_A.step"))
                assert (await c.call("mass_properties"))["volume_mm3"] == pytest.approx(volume[name], rel=1e-4), name
                await c.call("close_document")
            await c.call("activate_document", name="top.sldasm")

            # the components are as they were released; a part that changes is the only one to go out again
            again = await c.call("release", revision="B", dry_run=True, **(what | {"exports": ["step"]}))
            assert again["ready"] and again["plan"] == [], again
            await c.call("open_document", path="block.sldprt")
            await c.call("set_dimensions", values={"D1@Boss-Extrude1": 8})
            await c.call("save_document")
            await c.call("close_document")
            await c.call("activate_document", name="top.sldasm")
            done = await c.call("release", revision="B", component_revisions={"BLOCK-1": "B"}, **(what | {"exports": ["step"]}))
            assert log(tmp_path)[4:] == ["BLOCK-1 B", "TOP-1 B"] and [r["part_no"] for r in done["released"]] == ["BLOCK-1"]
            assert set(done["skipped"].values()) == {"PIN-1 A", "SUB-1 A"}

            used = await c.call("release_status", where_used="PIN-1")
            assert [(u["file"].lower(), u["direct"], [v.lower() for v in u.get("via", [])]) for u in used["used_in"]] == [
                ("sub.sldasm", True, []), ("pin.slddrw", True, []), ("top.sldasm", False, ["sub.sldasm"]), ("top.slddrw", False, ["top.sldasm"])], used
            assert {(r["part_no"], r["revision"]) for r in used["released_in"]} == {("SUB-1", "A"), ("TOP-1", "B")}
        finally:
            close_all(tmp_path)

    run(tmp_path, body)


def test_a_drawing_of_two_dash_numbers(tmp_path: Path):
    """BRK-001 went out with the drawing at A and B. The new BRK-002 goes on from there: at A it would set the drawing back and write over a row
    that was issued. BRK-003 followed at A, approved by somebody else: that row of the drawing stays as it was issued. The assembly's own drawing
    has another name than the assembly: open, it is named and not left behind."""
    alone = dict(drawing="brk.slddrw", exports=["step"], step_ap="214")
    what = dict(approved_by="QA", exports=["step", "pdf"], step_ap="214", components="release")

    async def body(c: Session):
        try:
            await block(c, 40, 30, 5)
            await c.call("save_document", path="brk.sldprt")
            await c.call("configuration_table", rows=[
                {"config": f"-00{i}", "dimensions": {"D1@Boss-Extrude1": 5 * i}, "properties": {"PartNo": f"BRK-00{i}"}} for i in (1, 2, 3)])
            await c.call("configurations", action="activate", name="-001")
            await c.call("save_document")
            await c.call("create_drawing", sheet="A3", isometric=False, annotations=False, configuration="-001", save_as="brk.slddrw")
            await c.call("add_view", orientation="isometric", configuration="-002", position=[330, 200])
            await c.call("add_view", orientation="isometric", configuration="-003", position=[330, 110])
            await c.call("save_document")
            rows = lambda: [r[1:3] + r[4:] for r in raw(_revision_rows)[2:]]  # without the zone and the date
            await c.call("activate_document", name="brk.sldprt")
            await c.call("release", revision="A", description="FIRST", approved_by="QA", **alone)
            await c.call("activate_document", name="brk.slddrw")
            issued = raw(_revision_rows)
            assert rows() == [["A", "FIRST", "QA"]], issued
            await c.call("activate_document", name="brk.sldprt")
            await c.call("configurations", action="activate", name="-003")
            for dry in (True, False):
                out = await c.call("release", revision="A", description="FIRST", approved_by="M. KAYA", dry_run=dry, **alone)
                assert [w for w in out["warnings"] if "Row A of the revision block of brk.SLDDRW keeps QA, of BRK-001 A." in w], out  # and not the date: it is the same
            await c.call("activate_document", name="brk.slddrw")
            assert raw(_revision_rows) == issued and (await c.call("custom_properties"))["properties"]["ApprovedBy"] == "M. KAYA"
            await c.call("activate_document", name="brk.sldprt")
            await c.call("configurations", action="activate", name="-001")
            await c.call("set_dimensions", values={"D1@Boss-Extrude1": 6}, configurations=["-001"])
            await c.call("release", revision="B", description="SECOND", approved_by="QA", **alone)
            await c.call("activate_document", name="brk.slddrw")
            assert rows() == [["A", "FIRST", "QA"], ["B", "SECOND", "QA"]]
            await c.call("close_document")
            await c.call("close_document", name="brk.sldprt")

            await c.call("new_document", kind="assembly")
            for i in (1, 2):
                await c.call("insert_component", path="brk.sldprt", position=[60 * (i - 1), 0, 0], fix=True, configuration=f"-00{i}")
            await c.call("custom_properties", set={"PartNo": "TOP-1"})
            await c.call("save_document", path="top.sldasm")
            await c.call("create_drawing", sheet="A3", isometric=False, annotations=False, save_as="GENERAL ARRANGEMENT.slddrw")
            await c.call("activate_document", name="top.sldasm")
            plan = await c.call("release", revision="A", description="THIRD", dry_run=True, **what)
            assert plan["suggested_revisions"] == {"BRK-002": "C"}, plan
            assert [p for p in plan["problems"] if "GENERAL ARRANGEMENT.SLDDRW is open and shows top.SLDASM" in p], plan["problems"]
            assert [w for w in plan["warnings"] if "belongs to BRK-001 B, BRK-002 C" in w], plan["warnings"]
            what["drawing"] = "GENERAL ARRANGEMENT.slddrw"
            err = await c.fails("release", revision="A", description="THIRD", component_revisions={"BRK-002": "A"}, **what)
            assert "brk.SLDDRW went out with BRK-001 B" in err and "it would go back. Release BRK-002 at a revision after B ('C')" in err, err
            assert log(tmp_path) == ["BRK-001 A", "BRK-003 A", "BRK-001 B"]
            done = await c.call("release", revision="A", description="THIRD", component_revisions=plan["suggested_revisions"], **what)
            assert log(tmp_path)[3:] == ["BRK-002 C", "TOP-1 A"] and "TOP-1_A.pdf" in [f["file"] for f in done["files"]]
            await c.call("open_document", path="brk.slddrw")
            assert rows() == [["A", "FIRST", "QA"], ["B", "SECOND", "QA"], ["C", "THIRD", "QA"]]
            assert (await c.call("custom_properties"))["properties"]["Revision"] == "C"
        finally:
            close_all(tmp_path)

    run(tmp_path, body)


def test_a_workspace_that_is_open_through_a_junction(tmp_path: Path):
    """As a user has it on a mapped drive. SolidWorks knows a document only by the path it was opened with, so by the file's real path it neither
    finds nor closes it. The plan leaves open what was open, with its unsaved changes, and nothing else."""
    ws, z = tmp_path / "ws", tmp_path / "Z"
    ws.mkdir()
    subprocess.run(["cmd", "/c", "mklink", "/J", str(z), str(ws)], check=True, capture_output=True)
    what = dict(revision="A", description="FIRST", approved_by="QA", exports=["step", "pdf"], step_ap="214", components="release", component_revisions={"PIN-1": "A"})

    def docs(sw):
        return {Path(d.GetPathName()).name.lower(): (Path(d.GetPathName()).parent.name, bool(d.Visible)) for d in sw.cast_all(sw.app.GetDocuments() or [], "IModelDoc2")}

    async def body(c: Session):
        try:
            await block(c, 10, 10, 5)
            await c.call("custom_properties", set={"PartNo": "PIN-1"})
            await c.call("save_document", path="pin.sldprt")
            await c.call("create_drawing", sheet="A4", isometric=False, annotations=False, save_as="pin.slddrw")
            await c.call("close_document")
            await c.call("close_document", name="pin.sldprt")
            await assembly(c, "top.sldasm", ("pin.sldprt", [0, 0, 0]), PartNo="TOP-1")
            await c.call("close_document")
            raw(lambda sw: sw.activate(sw.cast(sw.app.OpenDoc6(str(z / "top.sldasm"), 2, sw.C.swOpenDocOptions_Silent, "", 0, 0)[0], "IModelDoc2")))
            before = raw(docs)
            assert before["top.sldasm"] == ("Z", True) and "pin.slddrw" not in before
            plan = await c.call("release", dry_run=True, **what)
            assert plan["ready"] and plan["plan"][0]["exports"] == ["step", "pdf"], plan
            assert raw(docs) == before
            await c.call("open_document", path="pin.slddrw")
            await c.call("add_note", text="NOT SAVED YET", position=[60, 60])
            await c.call("activate_document", name="top.sldasm")
            before = raw(docs)
            assert (await c.call("release", dry_run=True, **what))["ready"] and raw(docs) == before
            await c.call("activate_document", name="pin.slddrw")
            assert (await c.call("sw_info"))["active"]["unsaved_changes"] is True
            await c.call("save_document")
            await c.call("activate_document", name="top.sldasm")
            await c.call("release", **what)
            assert log(ws) == ["PIN-1 A", "TOP-1 A"] and (ws / "releases" / "PIN-1" / "A" / "PIN-1_A.pdf").is_file()
        finally:
            close_all(ws)
            close_all(z)

    run(ws, body)


def test_a_part_that_is_open_through_a_junction_is_drawn_and_put_into_an_assembly(tmp_path: Path):
    """SolidWorks opens no second document of the file, so the one that is open is used, under the path that it was opened with."""
    ws, z = tmp_path / "ws", tmp_path / "Z"
    ws.mkdir()
    subprocess.run(["cmd", "/c", "mklink", "/J", str(z), str(ws)], check=True, capture_output=True)

    async def body(c: Session):
        try:
            for name, size in (("pin", 10), ("stud", 14)):
                await block(c, size, size, 5)
                await c.call("save_document", path=f"{name}.sldprt")
                await c.call("close_document")
            for name in ("pin", "stud"):
                raw(lambda sw, name=name: sw.activate(sw.cast(sw.app.OpenDoc6(str(z / f"{name}.sldprt"), 1, sw.C.swOpenDocOptions_Silent, "", 0, 0)[0], "IModelDoc2")))
            await assembly(c, "top.sldasm", ("pin.sldprt", [0, 0, 0]))
            pin = (await c.call("list_components"))["components"][0]["name"]
            assert (await c.call("mass_properties"))["volume_mm3"] == pytest.approx(500, rel=1e-6)
            await c.call("edit_component", components=[pin], action="replace", path="stud.sldprt")
            assert (await c.call("mass_properties"))["volume_mm3"] == pytest.approx(980, rel=1e-6)
            made = await c.call("create_drawing", model="pin.sldprt", sheet="A4", isometric=False, annotations=False)
            assert len(made["views"]) == 3 and Path(made["model"]) == z / "pin.sldprt", made
            await c.call("add_view", model="stud.sldprt", orientation="isometric")
            names = raw(lambda sw: sorted(Path(d.GetPathName()).name.lower() for d in sw.cast_all(sw.app.GetDocuments() or [], "IModelDoc2") if d.GetPathName()))
            assert names == ["pin.sldprt", "stud.sldprt", "top.sldasm"]
        finally:
            raw(lambda sw: [sw.app.CloseDoc(d.GetTitle()) for d in sw.cast_all(sw.app.GetDocuments() or [], "IModelDoc2") if d.GetType() == 3])
            close_all(ws)
            close_all(z)

    run(ws, body)


def test_a_part_in_a_sub_assembly_without_a_file(tmp_path: Path):
    """KIT is kept inside top. That q is used in there is found, or the answer says that it was not looked into."""

    async def body(c: Session):
        try:
            for name in ("p", "q"):
                await block(c, 10, 10, 5)
                await c.call("save_document", path=f"{name}.sldprt")
                await c.call("close_document")
            await assembly(c, "top.sldasm", ("p.sldprt", [0, 0, 0]), ("q.sldprt", [40, 0, 0]))
            await c.call("subassembly", action="form", components=["q-1"], name="KIT")
            await c.call("save_document")
            via = lambda out: [[v.lower() for v in u.get("via", [])] for u in out["used_in"] if u["file"].lower() == "top.sldasm"]
            assert via(await c.call("release_status", where_used="q.sldprt")) == [["kit (kept inside top.sldasm)"]]
            err = await c.fails("release", revision="A", description="x", approved_by="QA", exports=["step"], components="pack")
            assert "subassembly(action='save_out', name='KIT')" in err
            plan = await c.call("release", revision="A", description="x", approved_by="QA", exports=["step"], components="release", component_revisions={"p": "A", "q": "A"}, dry_run=True)
            assert [p for p in plan["problems"] if "KIT is kept inside" in p]
            await c.call("close_document")
            shut = await c.call("release_status", where_used="q.sldprt")
            assert via(shut) or "top.sldasm" in map(str.lower, shut["not_looked_into"]), shut
            assert via(await c.call("release_status", where_used="p.sldprt")) == [[]]
            await c.call("open_document", path="top.sldasm")
            await c.call("subassembly", action="save_out", name="KIT", path="KIT.sldasm")
            await c.call("save_document")
            out = await c.call("release_status", where_used="q.sldprt")
            assert {(u["file"].lower(), u["direct"]) for u in out["used_in"]} == {("kit.sldasm", True), ("top.sldasm", False)} and "not_looked_into" not in out
        finally:
            close_all(tmp_path)

    run(tmp_path, body)


def test_tolerances_and_the_files_that_go_out(tmp_path: Path):
    """An 80 x 50 x 10 plate with four holes 6.6: without annotations nothing is said; with a DimXpert scheme and a finish
    put on by hand the STEP file loses them, the eDrawings file has them, and the list holds the scheme."""

    async def body(c: Session):
        await plate(c, HOLES)
        try:
            assert not {"pmi", "pmi_warning"} & set(await c.call("export", path="plain.step", step_ap="214"))
            assert "pmi" not in await c.call("export", path="plain.eprt")
            scheme = (await c.call("dimxpert", datums=DATUMS))["annotations"]
            await c.call("add_surface_finish", face="face@40,10,-25", roughness="1.6")
            step = await c.call("export", path="plate.step", step_ap="214")
            assert f"({len(scheme) + 1}) are not in this file" in step["pmi_warning"]
            assert (await c.call("export", path="plate.eprt"))["pmi"] == "present"
            out = await c.call("dimxpert", action="export_list", path="plate.csv")
            assert out["characteristics"] == len(scheme) and len(out["not_listed"]) == 1 and "datums_not_read" not in out, out
            with open(tmp_path / "plate.csv", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            size = {float(r["nominal"]): (float(r["lower"]), float(r["upper"])) for r in rows if r["type"] == "Distance between"}
            tol = next(a["plus"] for a in scheme if a["kind"] == "DistanceBetween")
            assert size == {n: pytest.approx((n - tol, n + tol)) for n in (10, 50, 80)}
            position = next(r for r in rows if r["type"].startswith("Position"))
            assert position["datum references"].replace("(M)", "") == "A | B | C" and position["type"].startswith("Position Ø"), rows
            assert all(" to " in r["feature"] for r in rows if r["type"] == "Distance between"), rows
            assert [r["datum references"] for r in rows if r["type"] == "Datum"] == ["A", "B", "C"]
            await c.call("dimxpert", action="export_list", path="plate.xlsx")
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_an_assembly_in_edrawings_has_none_of_the_tolerances_of_its_parts(tmp_path: Path):
    """The export says so. A release that issues the .eprt of p with it says it only of the standard part and of the one that is kept
    inside the assembly, which have no release. Of p the second datum is hidden, and so not in its .eprt."""
    def hide(sw, state):
        next(a for a in pmi.annotations(sw.active()) if pmi.label(a).startswith("datum C")).Visible = state

    async def body(c: Session):
        try:
            for name in ("p", "iso_pin", "shim"):
                await block(c, 10, 10, 5)
                await c.call("add_datum", face="face@5,5,-5", label="A")
                if name == "p":
                    await c.call("add_datum", face="face@10,2,-5", label="C")
                    assert (await c.call("export", path="p.eprt")).items() >= {"pmi": "present"}.items()
                    raw(lambda sw: hide(sw, sw.C.swAnnotationHidden))
                    out = await c.call("export", path="p.eprt")
                    assert out["pmi"] == "present" and "so not in this file: datum C (" in out["pmi_note"], out
                await c.call("save_document", path=f"{name}.sldprt")
                await c.call("close_document")
            await assembly(c, "top.sldasm", ("p.sldprt", [0, 0, 0]), ("iso_pin.sldprt", [40, 0, 0]), ("shim.sldprt", [80, 0, 0]))
            raw(lambda sw: next(x for x in sw.cast_all(sw.assembly(sw.active()).GetComponents(True), "IComponent2") if x.Name2.startswith("shim")).MakeVirtual2(True))
            out = await c.call("export", path="top.easm")
            told = "annotations of copy of shim^top.sldprt (1), iso_pin.sldprt (1), p.sldprt (2) are not in this file"
            assert told in out["pmi_parts"].lower() and not {"pmi", "pmi_note"} & set(out), out
            await c.call("add_datum", face="face@p-1/5,5,-5", label="B")
            out = await c.call("export", path="top.easm")
            assert out["pmi"] == "present" and "pmi_note" not in out and told in out["pmi_parts"].lower(), out
            await c.call("save_document")
            done = await c.call("release", revision="A", description="x", approved_by="QA", exports=["eprt"], components="release", component_revisions={"p": "A"}, standard_parts=["iso*"])
            told = [w.lower() for w in done["warnings"] if "not in this file" in w]
            assert len(told) == 2 and "p_a.eprt: hidden in the model" in "".join(told) and "annotations of copy of shim^top.sldprt (1), iso_pin.sldprt (1) are not" in "".join(told), done
            assert pmi.in_edrawings(tmp_path / "releases" / "p" / "A" / "p_A.eprt") and (Path(done["folder"]) / "top_A.easm").exists(), done
        finally:
            close_all(tmp_path)

    run(tmp_path, body)


def test_a_drawing_that_shows_no_tolerances(tmp_path: Path):
    """The STEP file of a release has no tolerances. That is no loss when the drawing that goes out with it shows them, and is told when it does not."""

    async def body(c: Session):
        await plate(c, HOLES)
        try:
            await c.call("dimxpert", datums=DATUMS)
            await c.call("custom_properties", set={"PartNo": "PLATE-1"})
            await c.call("save_document", path="plate.sldprt")
            for rev, shown in (("A", False), ("B", True)):
                await c.call("activate_document", name="plate.sldprt")
                await c.call("create_drawing", sheet="A3", isometric=False, annotations=shown, save_as=f"{rev}.slddrw")
                done = await c.call("release", revision=rev, description="x", approved_by="QA", exports=["step", "pdf"], step_ap="214")
                assert bool([w for w in done.get("warnings", []) if "shows no datum, tolerance or finish" in w]) != shown, done
                assert not [w for w in done.get("warnings", []) if "could not be read" in w], done
        finally:
            close_all(tmp_path)

    run(tmp_path, body)


def test_a_copied_project_folder(tmp_path: Path):
    """v2 is a copy of v1, and its assembly still names the part of v1. Which of the two parts SolidWorks takes is told once it is open."""

    async def body(c: Session):
        try:
            await block(c, 10, 10, 5)
            await c.call("save_document", path="v1/pin.sldprt")
            await c.call("close_document")
            await assembly(c, "v1/top.sldasm", ("v1/pin.sldprt", [0, 0, 0]))
            close_all(tmp_path)
            shutil.copytree(tmp_path / "v1", tmp_path / "v2", ignore=shutil.ignore_patterns("~$*"))

            async def of_v2() -> list[bool | None]:
                """Whether the assembly in v2 uses the pin of v1 and that of v2: None no, False yes, True maybe."""
                rows = [(await c.call("release_status", where_used=f"{v}/pin.sldprt"))["used_in"] for v in ("v1", "v2")]
                return [next((u.get("ambiguous", False) for u in r if Path(u["file"]).parent.name == "v2"), None) for r in rows]

            assert await of_v2() == [True, True]
            await c.call("open_document", path="v2/top.sldasm")
            assert sorted(map(str, await of_v2())) == ["False", "None"]
        finally:
            close_all(tmp_path)

    run(tmp_path, body)


def test_holes_in_an_iges_file(tmp_path: Path):
    """A 100 x 60 x 20 plate with an M6 counterbore (6.6 and 11). From a file of NURBS surfaces, as many programs write it, it
    comes back with its cylinders; from one of surfaces of revolution with those, and the hint says how to get cylinders.
    The hole can then be taken out as a whole, which leaves 120000 mm3."""
    option = lambda sw: sw.app.GetUserPreferenceToggle(sw.C.swImportNeutralAnalyticalConversion)
    system = lambda sw, to=None: (sw.app.GetUserPreferenceIntegerValue(sw.C.swIGESSystem), to is None or sw.app.SetUserPreferenceIntegerValue(sw.C.swIGESSystem, to))[0]

    async def body(c: Session):
        await block(c, 100, 60, 20)
        await c.call("hole", size="M6", positions=[[50, 20, -30]], kind="counterbore")
        for file, kind in (("m.igs", "swIGES_STANDARD"), ("nurbs.igs", "swIGES_NURBS")):
            raw(lambda sw, kind=kind: system(sw, getattr(sw.C, kind)))
            await c.call("export", path=file)
        await c.call("close_document")
        was = raw(option)

        for file in ("nurbs.igs", "m.igs", "m.sat"):
            out = await c.call("import_file", path=file)
            try:
                assert raw(option) == was
                if file == "m.igs":
                    assert out["faces"] == {"plane": 7, "revolved": 2} and "export(path='m.sat')" in out["hint"], out
                    await c.call("export", path="m.sat")
                    continue
                assert out["faces"] == {"plane": 7, "cylinder": 2} and "hint" not in out, out
                bores = (await c.call("list_faces", type="cylinder"))["faces"]
                assert {round(f["radius"], 3) for f in bores} == {3.3, 5.5}
                await c.call("delete_faces", faces=[f"face:{bores[0]['i']}"])
                assert (await c.call("mass_properties"))["volume_mm3"] == pytest.approx(120000, abs=0.5)
            finally:
                await c.call("close_document")

    asked = raw(system)
    try:
        run(tmp_path, body)
    finally:
        raw(lambda sw: system(sw, asked))


def test_a_new_revision_of_an_import(tmp_path: Path):
    """A is a 120 x 80 x 20 plate with a hole 8 x 15 in its end, B the same without it, C only 60 long, D without the hole and 26 thick.
    SolidWorks leaves our own features, a hole 4.5 through the plate at x = 100 and a boss 10 x 4 on top, without a face whatever the
    file says. They are put on the top of B again. C is refused, because the hole would hang in the air and half of the boss is over its
    edge, and D too: they do not go up with its top, so the boss is inside the plate and the hole ends 6 below its top. E is 1 shorter
    than B and has a bore 20 through its middle: with an open slot of our own at the end, drawn 5 past the edge of B, a centre line in
    its sketch that ends on that edge, and a datum on the top, which is known by its middle, it is taken all the same. No file is once
    there is a fillet on an edge of the import, which SolidWorks does not find again."""
    boss, hole = math.pi * 5 ** 2 * 4, math.pi * 4.5 ** 2 / 4 * 20
    volume = {"A": 192000 - math.pi * 16 * 15 + boss - hole, "B": 192000 + boss - hole, "D": 249600 - hole, "E": 119 * 80 * 20 - math.pi * 100 * 20 + boss - hole}
    bores = {"A": ([0, 10, -40], 4, {"depth": 15}), "E": ([60, 20, -40], 10, {"end": "through_all"})}
    link = lambda sw, on=None: (sw.app.GetUserPreferenceToggle(sw.C.swMultiCAD_Enable3DInterconnect), on is None or sw.app.SetUserPreferenceToggle(sw.C.swMultiCAD_Enable3DInterconnect, on))[0]

    async def body(c: Session):
        for name, x, thick in (("A", 120, 20), ("B", 120, 20), ("C", 60, 20), ("D", 120, 26), ("E", 119, 20)):
            await block(c, x, 80, thick)
            if name in bores:
                centre, radius, how = bores[name]
                await c.call("start_sketch", on=f"face@{','.join(map(str, centre))}")
                await c.call("sketch", coords="model", entities=[{"type": "circle", "center": centre, "radius": radius}])
                await c.call("finish_sketch")
                await c.call("extrude", cut=True, **how)
            await c.call("export", path=f"{name}.step", step_ap="214")
            await c.call("close_document")
        (tmp_path / "noise.step").write_text("no STEP file")
        arrives = lambda name: shutil.copyfile(tmp_path / f"{name}.step", tmp_path / "motor.step")
        arrives("A")
        await c.call("import_file", path="motor.step", save_as="motor.sldprt")
        try:
            await c.call("hole", size="M4", positions=[[100, 20, -20]], kind="simple")
            await c.call("start_sketch", on="face@60,20,-60")
            await c.call("sketch", coords="model", entities=[{"type": "circle", "center": [60, 20, -60], "radius": 5}])
            await c.call("finish_sketch")
            await c.call("extrude", depth=4)
            size = lambda: c.call("mass_properties")
            assert (await size())["volume_mm3"] == pytest.approx(volume["A"], abs=0.1)
            name = next(f["name"] for f in (await c.call("list_features"))["features"] if f["type"] == "MBimport")
            assert "Save the part first" in await c.fails("import_file", path="motor.step", replace=name)
            await c.call("save_document")
            assert "has not changed since" in await c.fails("import_file", path="motor.step", replace=name)
            assert "SolidWorks takes no other file for it" in await c.fails("import_file", path="B.step", replace=name)
            arrives("B")
            out = await c.call("import_file", path="motor.step", replace=name)
            assert out["volume_after_mm3"] == pytest.approx(volume["B"], abs=0.1) and out["feature"] == name and "broken" not in out, out
            assert out["size_mm"] == pytest.approx([120, 24, 80], abs=0.01) and [n[:2] for n in out["reattached"]] == ["M4", "Bo"], out
            assert (await c.call("list_features"))["rebuild_errors"] == 0
            await c.call("save_document")
            for bad in ("C", "D", "noise"):
                arrives(bad)
                err = await c.fails("import_file", path="motor.step", replace=name)
                assert "was not taken into" in err and "opened again as it was saved" in err, err
                assert ("could not read" if bad == "noise" else "hangs where it was" if bad == "D" else "error") in err, err
                assert ("Boss-Extrude1 (reaches beyond the edge of its new face)" in err) is (bad == "C"), err
                assert (await size())["volume_mm3"] == pytest.approx(volume["B"], abs=0.1)
            arrives("D")
            out = await c.call("import_file", path="motor.step", replace=name, keep_broken=True)
            assert out["volume_after_mm3"] == pytest.approx(volume["D"], abs=0.1) and "reattached" not in out, out
            assert any(b.startswith("M4") for b in out["broken"]) and any(b.startswith("Boss") for b in out["broken"]), out
            await c.call("close_document", save=False)
            await c.call("open_document", path="motor.sldprt")
            await c.call("start_sketch", on="face@90,20,-60")
            await c.call("sketch", coords="model", entities=[
                {"type": "rectangle", "corner1": [110, 20, -55], "corner2": [125, 20, -65]}, {"type": "line", "from": [90, 20, -72], "to": [120, 20, -72], "construction": True}])
            await c.call("finish_sketch")
            await c.call("extrude", cut=True, depth=5)
            await c.call("add_datum", face="face@30,20,-40", label="B")
            assert (await size())["volume_mm3"] == pytest.approx(volume["B"] - 10 * 10 * 5, abs=0.1)
            await c.call("save_document")
            arrives("E")
            out = await c.call("import_file", path="motor.step", replace=name)
            assert [n[:2] for n in out["reattached"]] == ["M4", "Bo", "Cu", "da"] and "broken" not in out, out
            assert out["volume_after_mm3"] == pytest.approx(volume["E"] - 9 * 10 * 5, abs=0.1) and out["size_mm"] == pytest.approx([119, 24, 80], abs=0.01), out
            await c.call("fillet", edges=["edge@119,10,-80"], radius=5)
            assert (await size())["volume_mm3"] == pytest.approx(volume["E"] - 9 * 10 * 5 - (1 - math.pi / 4) * 25 * 20, abs=0.1)
            await c.call("save_document")
            arrives("A")
            assert "Fillet1 (error" in await c.fails("import_file", path="motor.step", replace=name)
        finally:
            close_all(tmp_path)

    was = raw(lambda sw: link(sw, True))
    try:
        run(tmp_path, body)
        assert raw(link) is True
    finally:
        raw(lambda sw: link(sw, was))


def test_an_outline_with_a_fillet_over_the_edge_of_a_new_revision(tmp_path: Path):
    """A plate that gets shorter, 120, 100, 82 and 79 long. On it are a boss from x = 40 to 80 with a fillet of 3 round its foot and a pocket
    from 88 to 105 with a chamfer round its mouth. SolidWorks loses all roundings with every new file. What then stands beyond the end
    of the plate is told, although no corner of the sketch was on the face. So is a D-shaped boss whose round side ends at 81, but not a
    round one that ends at 78 and had a fillet to 81."""
    key = lambda sw: sw.C.swMultiCAD_Enable3DInterconnect

    async def body(c: Session):
        for length in (120, 100, 82, 79):
            await block(c, length, 80, 20)
            await c.call("export", path=f"{length}.step", step_ap="214")
            await c.call("close_document")
        shutil.copyfile(tmp_path / "120.step", tmp_path / "motor.step")
        await c.call("import_file", path="motor.step", save_as="motor.sldprt")
        try:
            for x0, x1, how, rounding, size in ((40, 80, {"depth": 4}, "fillet", {"radius": 3}), (88, 105, {"depth": 5, "cut": True}, "chamfer", {"distance": 1})):
                await c.call("start_sketch", on="face@5,20,-5")
                await c.call("sketch", coords="model", entities=[{"type": "rectangle", "corner1": [x0, 20, -30], "corner2": [x1, 20, -50]}])
                await c.call("finish_sketch")
                await c.call("extrude", **how)
                await c.call(rounding, edges=[f"edge@{(x0 + x1) / 2},20,-30", f"edge@{(x0 + x1) / 2},20,-50", f"edge@{x0},20,-40", f"edge@{x1},20,-40"], **size)
            for entities in ([{"type": "arc", "center": [70, 20, -66], "start": [70, 20, -55], "end": [70, 20, -77]}, {"type": "line", "from": [70, 20, -77], "to": [70, 20, -55]}],
                             [{"type": "circle", "center": [68, 20, -15], "radius": 10}]):
                await c.call("start_sketch", on="face@5,20,-5")
                await c.call("sketch", coords="model", entities=entities)
                await c.call("finish_sketch")
                await c.call("extrude", depth=4)
            await c.call("fillet", edges=["edge@78,20,-15"], radius=3)
            await c.call("save_document")
            name = next(f["name"] for f in (await c.call("list_features"))["features"] if f["type"] == "MBimport")
            beyond = "reaches beyond the edge of its new face"
            for length, boss, pocket in ((100, None, beyond), (82, None, "error: CutNotIntersectModel"), (79, beyond, "error: CutNotIntersectModel")):
                shutil.copyfile(tmp_path / f"{length}.step", tmp_path / "motor.step")
                out = await c.call("import_file", path="motor.step", replace=name, keep_broken=True)
                assert out["reattached"] == [*([] if boss else ["Boss-Extrude1", "Boss-Extrude2"]), "Boss-Extrude3"] and "was not checked" not in out["note"], (length, out)
                assert (f"Boss-Extrude2 ({beyond})" in out["broken"]) is bool(boss), (length, out)
                assert [f"Boss-Extrude1 ({boss})" in out["broken"], f"Cut-Extrude1 ({pocket})" in out["broken"]] == [bool(boss), True], (length, out)
                await c.call("close_document", save=False)
                await c.call("open_document", path="motor.sldprt")
        finally:
            close_all(tmp_path)

    was = raw(lambda sw: sw.app.GetUserPreferenceToggle(key(sw)))
    try:
        raw(lambda sw: sw.app.SetUserPreferenceToggle(key(sw), True))
        run(tmp_path, body)
    finally:
        raw(lambda sw: sw.app.SetUserPreferenceToggle(key(sw), was))


def test_a_datum_on_a_face_that_the_new_file_does_not_have(tmp_path: Path):
    """A is a 120 x 80 x 20 plate with a bore 8 x 15 in its end, B the same without it. Datum A of our own is on the bore, datum B on top.
    SolidWorks leaves both without a face: B is put on the top again, A is told, and is a reason to go back to the old file."""
    key = lambda sw: sw.C.swMultiCAD_Enable3DInterconnect

    async def body(c: Session):
        for name in ("A", "B"):
            await block(c, 120, 80, 20)
            if name == "A":
                await c.call("start_sketch", on="face@0,10,-40")
                await c.call("sketch", coords="model", entities=[{"type": "circle", "center": [0, 10, -40], "radius": 4}])
                await c.call("finish_sketch")
                await c.call("extrude", cut=True, depth=15)
            await c.call("export", path=f"{name}.step", step_ap="214")
            await c.call("close_document")
        shutil.copyfile(tmp_path / "A.step", tmp_path / "motor.step")
        await c.call("import_file", path="motor.step", save_as="motor.sldprt")
        try:
            await c.call("add_datum", face="face@5,14,-40", label="A")
            await c.call("add_datum", face="face@60,20,-40", label="B")
            await c.call("save_document")
            name = next(f["name"] for f in (await c.call("list_features"))["features"] if f["type"] == "MBimport")
            shutil.copyfile(tmp_path / "B.step", tmp_path / "motor.step")
            out = await c.call("import_file", path="motor.step", replace=name, keep_broken=True)
            assert [b[:8] for b in out["broken"]] == ["datum A "] and [b[:8] for b in out["reattached"]] == ["datum B "] and "could not be read" not in out["note"], out
            await c.call("close_document", save=False)
            await c.call("open_document", path="motor.sldprt")
            assert "these annotations lose the face they were put on: datum A " in await c.fails("import_file", path="motor.step", replace=name)
        finally:
            close_all(tmp_path)

    was = raw(lambda sw: sw.app.GetUserPreferenceToggle(key(sw)))
    try:
        raw(lambda sw: sw.app.SetUserPreferenceToggle(key(sw), True))
        run(tmp_path, body)
    finally:
        raw(lambda sw: sw.app.SetUserPreferenceToggle(key(sw), was))
