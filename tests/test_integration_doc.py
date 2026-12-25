"""Documents, exports, markings and releases against a real SolidWorks."""

from __future__ import annotations

import csv
import json
import stat
import struct
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()


def raw(fn):
    """Call SolidWorks from the test itself, for what no tool sets or reads: fn gets the session (com.SW)."""
    from solidworks_mcp.com import SW, on_com

    return on_com(lambda: fn(SW))


async def block(c: Session, x: float, y: float, z: float, **doc) -> None:
    await c.call("new_document", kind="part", **doc)
    await c.call("start_sketch", on="plane:Top")
    await c.call("sketch", entities=[{"type": "rectangle", "corner1": [0, 0], "corner2": [x, y]}])
    await c.call("finish_sketch")
    await c.call("extrude", depth=z)


def stl_size(path: Path) -> list[float]:
    data = path.read_bytes()
    n = struct.unpack("<I", data[80:84])[0]
    pts = [struct.unpack_from("<3f", data, 84 + 50 * i + 12 + 12 * k) for i in range(n) for k in range(3)]
    return [max(p[a] for p in pts) - min(p[a] for p in pts) for a in range(3)]


def test_mesh_units_and_the_users_options(tmp_path: Path):
    """An STL is written and read in mm whatever unit SolidWorks' own options say, and the options stay the user's."""

    def options(sw, *values):
        C = sw.C
        keys = (C.swExportStlUnits, C.swImportStlVrmlUnits, C.swStepAP, C.swDxfMultiSheetOption)
        was = [sw.app.GetUserPreferenceIntegerValue(k) for k in keys]
        for k, v in zip(keys, values):
            sw.app.SetUserPreferenceIntegerValue(k, v)
        return was

    async def body(c: Session):
        await block(c, 100, 40, 10)
        try:
            out = await c.call("export", path="block.stl")
            assert out["units"] == "mm" and out["size_mm"] == pytest.approx([100, 10, 40], abs=1e-3)
            assert stl_size(tmp_path / "block.stl") == pytest.approx([100, 10, 40], abs=1e-3)
            assert (await c.call("export", path="block.step", step_ap="214"))["step_protocol"] == "AP214"
        finally:
            await c.call("close_document")
        for units, k in (("mm", 1), ("in", 25.4)):
            await c.call("import_file", path="block.stl", mesh_units=units)
            try:
                assert (await c.call("bounding_box"))["size"] == pytest.approx([100 * k, 10 * k, 40 * k], rel=1e-5)
            finally:
                await c.call("close_document")

    odd = (3, 2, 203, 1)  # inches out, metres in, AP203, one DXF file per sheet
    was = raw(lambda sw: options(sw, *odd))
    try:
        run(tmp_path, body)
        assert raw(options) == list(odd)
    finally:
        raw(lambda sw: options(sw, *was))


def test_saving_opening_and_equations(tmp_path: Path):
    """Another file is not replaced unasked, read-only stays read-only, and equations say what unit they answer in."""

    async def body(c: Session):
        await block(c, 20, 20, 5)
        await c.call("save_document", path="plate.sldprt")
        first = (tmp_path / "plate.sldprt").read_bytes()
        assert (await c.call("save_document", path="plate"))["saved"].lower().endswith("plate.sldprt")  # its own file
        await c.call("export", path="plate.step", step_ap="214")
        await c.call("import_file", path="plate.step")  # SolidWorks gives it the name of the part that is open
        info = await c.call("sw_info")
        assert info["active"]["path"] is None and len({d["title"].lower() for d in info["documents"]}) == 2, info["documents"]
        await c.call("close_document")
        assert (await c.call("sw_info"))["active"]["path"].lower().endswith("plate.sldprt")
        await c.call("close_document")
        await block(c, 30, 30, 5, units="ips")
        try:
            before = (tmp_path / "plate.sldprt").read_bytes()
            assert "overwrite=true" in await c.fails("save_document", path="plate.sldprt")
            assert (tmp_path / "plate.sldprt").read_bytes() == before and len(first) > 1000
            out = await c.call("equations", add=['"T" = 2.5mm', '"M" = "SW-Mass"', '"D1@Boss-Extrude1" = "T" * 3'])
            assert out["value_units"] == "ips" and "own units" in out["note"] and "unresolved" not in out
            assert out["equations"][0]["value"] == pytest.approx(2.5 / 25.4, abs=1e-6) and out["equations"][2]["dimension_mm"] == pytest.approx(7.5)
            assert (await c.call("bounding_box"))["size"][1] == pytest.approx(7.5, abs=1e-6)
            assert (await c.call("save_document", path="plate.sldprt", overwrite=True))["saved"]
        finally:
            await c.call("close_document")
        opened = await c.call("open_document", path="plate.sldprt", read_only=True)
        try:
            assert opened["read_only"] is True and "warning" not in opened
            await c.call("custom_properties", set={"Revision": "B"})
            assert "read-only" in await c.fails("save_document")
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_a_typed_property_takes_its_value(tmp_path: Path):
    """Date and Number properties, as company templates define them, take the text a tool sets."""

    async def body(c: Session):
        await block(c, 20, 20, 5)
        try:
            def typed(sw):
                cpm = sw.cast(sw.active().Extension.CustomPropertyManager(""), "ICustomPropertyManager")
                cpm.Add3("ReleaseDate", sw.C.swCustomInfoDate, "1/1/2020", sw.C.swCustomPropertyDeleteAndAdd)
                cpm.Add3("Revision", sw.C.swCustomInfoNumber, "7", sw.C.swCustomPropertyDeleteAndAdd)

            raw(typed)
            got = (await c.call("custom_properties", set={"ReleaseDate": "2026-12-23", "Revision": "8"}))["properties"]
            assert "2026" in got["ReleaseDate"] and "23" in got["ReleaseDate"] and got["Revision"] == "8", got  # a date in the computer's format
            got = (await c.call("custom_properties", set={"ReleaseDate": "on hold", "Revision": "B"}))["properties"]
            assert got == {"ReleaseDate": "on hold", "Revision": "B"}
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_sheets_in_a_dxf_and_a_release_taken_back(tmp_path: Path):
    """A DXF holds the sheets asked for and only those need the marking. A release that fails half way leaves neither
    a revision nor a row behind, and the next try issues the part once."""

    async def body(c: Session):
        await block(c, 60, 40, 10)
        await c.call("custom_properties", set={"PartNo": "BRK-7", "ExportControl": "ITAR"})
        await c.call("save_document", path="brk.sldprt")
        try:
            await c.call("create_drawing", sheet="A3", isometric=False, save_as="brk.slddrw")
            await c.call("add_note", text="FINISH PER MILITARY SPEC MIL-A-8625", position=[30, 60])
            assert "'ITAR' is not shown on Sheet1" in await c.fails("export", path="brk.tif")
            assert "'ITAR' is not shown on Sheet1" in await c.fails("release", revision="A", description="FIRST", approved_by="QA")
            await c.call("add_note", text="ITAR", position=[30, 30])
            await c.call("sheets", action="add", name="Second", size="A3")
            await c.call("add_note", text="SECOND SHEET", position=[30, 30])
            await c.call("sheets", action="activate", name="Sheet1")
            one = await c.call("export", path="one.dxf", all_sheets=False)
            assert one["marking"] == "ITAR" and "SECOND SHEET" not in (tmp_path / "one.dxf").read_text("latin-1")
            assert "not shown on Second" in await c.fails("export", path="both.dxf")
            await c.call("sheets", action="activate", name="Second")
            await c.call("add_note", text="ITAR", position=[30, 50])
            await c.call("sheets", action="activate", name="Sheet1")
            await c.call("export", path="both.dxf")
            assert "SECOND SHEET" in (tmp_path / "both.dxf").read_text("latin-1")

            blocked = tmp_path / "releases" / "BRK-7" / "A" / "BRK-7_A.pdf"
            blocked.mkdir(parents=True)  # the PDF cannot be written: everything before it has been done by then
            err = await c.fails("release", revision="A", description="FIRST", approved_by="QA")
            assert "Nothing was released. The revision stamp was taken back." in err
            for name in ("brk.slddrw", "brk.sldprt"):
                await c.call("activate_document", name=name)
                info = await c.call("sw_info")
                assert "Revision" not in (await c.call("custom_properties"))["properties"] and not info["active"]["unsaved_changes"], name
            assert not (tmp_path / "releases" / "release_log.csv").exists() and [p.name for p in blocked.parent.iterdir()] == ["BRK-7_A.pdf"]
            blocked.rmdir()

            await c.call("activate_document", name="brk.slddrw")
            done = await c.call("release", revision="A", description="FIRST", approved_by="QA")
            assert done["revision_table"] == "created"  # the table of the failed try is gone
            table = raw(lambda sw: _revision_rows(sw))
            assert sum("A" in row for row in table) == 1, table
            with open(done["log"], newline="", encoding="utf-8") as f:
                assert [r["revision"] for r in csv.DictReader(f)] == ["A"] * 4
            folder = Path(done["folder"])
            assert all(not p.stat().st_mode & stat.S_IWRITE for p in folder.iterdir())
            assert json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["audit"]["seq"] > 10
            assert "issued" in await c.fails("export", path="releases/BRK-7/A/BRK-7_A.pdf")
        finally:
            await c.call("close_document", name="brk.slddrw")
            await c.call("close_document", name="brk.sldprt")

    run(tmp_path, body, "--require-marking")


def _revision_rows(sw):
    drw = sw.drawing(sw.active("drawing"))
    ta = sw.cast(sw.cast(drw.GetCurrentSheet(), "ISheet").RevisionTable, "ITableAnnotation")
    return [[ta.Text2(r, k, True) for k in range(ta.ColumnCount)] for r in range(ta.RowCount)]


def test_assemblies_are_looked_into(tmp_path: Path):
    """The parts of an assembly count for its marking and its release although SolidWorks holds them lightweight, and
    the parts of an assembly that a drawing shows as well."""

    def light(name: str):
        """Open a file as the user may have, with its parts lightweight."""

        def opened(sw):
            C = sw.C
            how = C.swOpenDocOptions_Silent | C.swOpenDocOptions_OverrideDefaultLoadLightweight | C.swOpenDocOptions_LoadLightweight
            sw.activate(sw.cast(sw.app.OpenDoc6(str(tmp_path / name), 3 if name.endswith("drw") else 2, how, "", 0, 0)[0], "IModelDoc2"))

        raw(opened)

    async def body(c: Session):
        await block(c, 20, 20, 5)
        await c.call("custom_properties", set={"ExportControl": "ITAR"})
        await c.call("save_document", path="itar.sldprt")
        await c.call("shell", thickness=1, remove_faces=["face@10,5,-10"])
        await c.call("set_dimensions", values={"D1@Shell1": 500})
        await c.call("save_document", path="broken.sldprt")
        await c.call("close_document")
        for name in ("itar", "broken"):
            await c.call("new_document", kind="assembly")
            await c.call("insert_component", path=f"{name}.sldprt", fix=True)
            await c.call("custom_properties", set={"ExportControl": "EAR99"})
            await c.call("save_document", path=f"{name}.sldasm")
            if name == "itar":
                await c.call("create_drawing", sheet="A3", isometric=False, annotations=False, save_as="itar.slddrw")
                await c.call("add_note", text="EAR99", position=[30, 30])
                await c.call("close_document", save=True)
            await c.call("close_document", name=f"{name}.sldasm")
        for name, out in (("itar.sldasm", "a.step"), ("itar.slddrw", "a.pdf")):
            light(name)
            try:
                assert "itar.SLDPRT: ITAR" in (await c.call("export", path=out))["warning"], name
            finally:
                await c.call("close_document")
        light("broken.sldasm")
        try:
            err = await c.fails("release", revision="A", description="FIRST", approved_by="QA", exports=["step"])
            assert "broken.SLDPRT: Shell1" in err
        finally:
            await c.call("close_document")
        (tmp_path / "itar.sldprt").rename(tmp_path / "moved.sldprt")
        await c.call("open_document", path="itar.sldasm")
        try:
            assert "its file is missing" in await c.fails("release", revision="A", description="FIRST", approved_by="QA", exports=["step"])
        finally:
            await c.call("close_document")

    run(tmp_path, body)
