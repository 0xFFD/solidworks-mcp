"""Documents, exports, markings and releases against a real SolidWorks."""

from __future__ import annotations

import asyncio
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


def stl_box(path: Path) -> tuple[list[float], list[float]]:
    data = path.read_bytes()
    n = struct.unpack("<I", data[80:84])[0]
    pts = [struct.unpack_from("<3f", data, 84 + 50 * i + 12 + 12 * k) for i in range(n) for k in range(3)]
    return [min(p[a] for p in pts) for a in range(3)], [max(p[a] for p in pts) for a in range(3)]


def stl_size(path: Path) -> list[float]:
    return [b - a for a, b in zip(*stl_box(path))]


async def imported_box(c: Session, path: str) -> dict:
    """The box of the model in a STEP or Parasolid file."""
    await c.call("import_file", path=path)
    try:
        return await c.call("bounding_box")
    finally:
        await c.call("close_document")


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


def test_mesh_fineness_and_position(tmp_path: Path):
    """The mesh is as fine as asked and stays where the model is; the user's own mesh options are left alone."""

    def options(sw, *values):
        C, app = sw.C, sw.app
        limits = (C.swSTLDeviation, C.swSTLAngleTolerance)
        was = (app.GetUserPreferenceIntegerValue(C.swSTLQuality), app.GetUserPreferenceIntegerValue(C.swExportStlUnits),
               app.GetUserPreferenceToggle(C.swSTLDontTranslateToPositive), *(app.GetUserPreferenceDoubleValue(k) for k in limits))
        if values:
            app.SetUserPreferenceIntegerValue(C.swExportStlUnits, values[1])
            app.SetUserPreferenceToggle(C.swSTLDontTranslateToPositive, values[2])
            if values[0] == C.swSTLQuality_Custom:  # it only becomes custom through these
                for k, v in zip(limits, values[3:]):
                    app.SetUserPreferenceDoubleValue(k, v)
            else:
                app.SetUserPreferenceIntegerValue(C.swSTLQuality, values[0])
        return was

    async def body(c: Session):
        await c.call("new_document", kind="part")
        await c.call("start_sketch", on="plane:Top")
        await c.call("sketch", entities=[{"type": "circle", "center": [50, 30], "radius": 10}])
        await c.call("finish_sketch")
        await c.call("extrude", depth=20)  # x 40 to 60, y 0 to 20, z -40 to -20
        try:
            out = await c.call("export", path="a.stl")  # by the user's options, which move it
            assert out["moved_mm"] == [0, 0, 40] and "keep_position" in out["note"]
            # n facets round the hole make 2 n triangles on the side and n - 2 on either end: 4 n - 4
            for mesh, least in (({"angle": 10}, 36), ({"deviation": 0.01}, 71)):  # 360 / 10, and pi / acos(1 - 0.01 / 10)
                for name in ("b.stl", "b.3mf"):
                    out = await c.call("export", path=name, mesh=mesh)
                    assert 4 * least - 4 <= out["triangles"] <= 4.4 * least and "moved_mm" not in out, out
                    assert out["size_mm"] == pytest.approx([20, 20, 20], abs=0.08) and out["units"] == "mm"
            coarse, fine = [(await c.call("export", path="c.stl", mesh={"quality": q}))["triangles"] for q in ("coarse", "fine")]
            assert coarse < fine
            assert "0.5 to 30" in await c.fails("export", path="d.stl", mesh={"angle": 0}) and "applies to" in await c.fails("export", path="d.step", mesh={"angle": 5})
        finally:
            await c.call("close_document")
        out = await c.call("import_file", path="b.stl", mesh_units="in")
        await c.call("close_document")
        assert out["size_mm"] == pytest.approx([508, 508, 508], abs=2)  # a wrong unit shows at once

    was = raw(options)
    try:
        raw(lambda sw: options(sw, 3, 3, False, 0.00005, 0.2))  # custom, in inches, moved into positive coordinates
        before = raw(options)
        assert before[:3] == (3, 3, False)
        run(tmp_path, body)
        assert raw(options) == pytest.approx(before, rel=0.01)
    finally:
        raw(lambda sw: options(sw, *was))


def test_an_assembly_is_released_with_its_components(tmp_path: Path):
    """The parts of an assembly are compared with their releases, and a packed set opens without the originals."""

    async def body(c: Session):
        for name, size in (("plate", 40), ("bolt", 10)):
            template = raw(lambda sw: sw.app.GetUserPreferenceStringValue(sw.C.swDefaultTemplatePart))
            await block(c, size, size, 5, **({"template": Path(template).name} if name == "bolt" else {}))  # from SolidWorks' template folder
            await c.call("custom_properties", set={"PartNo": f"{name.upper()}-1"})
            await c.call("save_document", path=f"{name}.sldprt")
            if name == "plate":
                await c.call("release", revision="A", description="FIRST", approved_by="QA", exports=["step"])
                assert (await c.call("release_status"))["active"]["state"] == "as released"
            await c.call("close_document")
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="plate.sldprt", fix=True)
            await c.call("insert_component", path="bolt.sldprt", position=[60, 0, 0])
            await c.call("custom_properties", set={"PartNo": "TOP-1"})
            await c.call("save_document", path="top.sldasm")
            await c.call("create_drawing", sheet="A3", isometric=False, annotations=False, save_as="top.slddrw")
            what = dict(revision="A", description="FIRST", approved_by="QA")
            before = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*.sld*")}
            dry = await c.call("release", **what, components="check", dry_run=True)
            assert not dry["ready"] and len(dry["problems"]) == 1 and "bolt.SLDPRT (BOLT-1) is not released" in dry["problems"][0]
            assert dry["components"] == {"bolt.SLDPRT": "not released", "plate.SLDPRT": "PLATE-1 A"}
            assert {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*.sld*")} == before and not (tmp_path / "releases" / "TOP-1").exists()
            assert "is not released" in await c.fails("release", **what, components="check")
            done = await c.call("release", **what, components="pack")
            assert (await c.call("release_status", part_no="TOP-1"))["ok"] is True
            assert (await c.call("release_status"))["active"]["part_no"] == "TOP-1"
        finally:
            await c.call("close_document", name="top.slddrw")
            await c.call("close_document", name="top.sldasm")
        assert (tmp_path / "plate.sldprt").read_bytes() == (tmp_path / "releases" / "PLATE-1" / "A" / "plate.sldprt").read_bytes()  # the assembly's release left it alone

        await c.call("open_document", path=str(Path(done["folder"]) / "assembly_files" / "top.slddrw"))
        try:
            loaded = raw(lambda sw: [d.GetPathName() for d in sw.cast_all(sw.app.GetDocuments(), "IModelDoc2")])
            assert len(loaded) == 4 and {Path(p).parent.name for p in loaded} == {"assembly_files"}, loaded  # the originals are still there
        finally:
            await c.call("close_document")

    run(tmp_path, body)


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

            folder = tmp_path / "releases" / "BRK-7" / "A"

            async def block_the_pdf():
                while not folder.is_dir():  # made after the documents were stamped, and the STEP file goes first
                    await asyncio.sleep(0.01)
                (folder / "BRK-7_A.pdf").mkdir()

            await c.call("save_document")
            native = [tmp_path / "brk.slddrw", tmp_path / "brk.sldprt"]
            before = [p.read_bytes() for p in native]
            err, _ = await asyncio.gather(c.fails("release", revision="A", description="FIRST", approved_by="QA"), block_the_pdf())
            assert "BRK-7_A.pdf is a folder" in err and "Nothing was released. The revision stamp was taken back." in err
            assert [p.read_bytes() for p in native] == before and not folder.parent.exists() and not (tmp_path / "releases" / "release_log.csv").exists()
            for p in native:
                await c.call("activate_document", name=p.name)
                assert "Revision" not in (await c.call("custom_properties"))["properties"], p.name

            await c.call("activate_document", name="brk.slddrw")
            done = await c.call("release", revision="A", description="FIRST", approved_by="QA")
            assert done["revision_table"] == "created"  # the table of the failed try is gone
            table = raw(lambda sw: _revision_rows(sw))
            assert sum("A" in row for row in table) == 1, table
            with open(done["log"], newline="", encoding="utf-8") as f:
                assert [Path(r["file"]).name for r in csv.DictReader(f) if r["revision"] == "A"] == [
                    "brk.SLDPRT", "brk.SLDDRW", "BRK-7_A.step", "BRK-7_A.pdf", "manifest.json"]
            assert not (await c.call("sw_info"))["active"]["unsaved_changes"] and Path(done["folder"]) == folder
            assert all(not p.stat().st_mode & stat.S_IWRITE for p in folder.iterdir())
            assert json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["audit"]["seq"] > 10
            assert "issued" in await c.fails("export", path="releases/BRK-7/A/BRK-7_A.pdf")
        finally:
            await c.call("close_document", name="brk.slddrw")
            await c.call("close_document", name="brk.sldprt")

    run(tmp_path, body, "--require-marking")


def test_a_dash_number_is_released_from_its_drawing(tmp_path: Path):
    """The model files are those of the configuration on the drawing, the other one stays active, and the stamp goes to
    the dash number that is released. Closing the part while its drawing is open throws nothing away."""

    async def body(c: Session):
        await block(c, 60, 40, 10)
        await c.call("save_document", path="brk.sldprt")
        try:
            await c.call("configuration_table", rows=[
                {"config": f"-00{i}", "dimensions": {"D1@Boss-Extrude1": 10 * i}, "properties": {"PartNo": f"BRK-1-00{i}"}} for i in (1, 2)])
            await c.call("configurations", action="activate", name="-001")
            await c.call("save_document")
            await c.call("create_drawing", sheet="A3", isometric=False, configuration="-002", save_as="brk-002.slddrw")
            await c.call("add_note", text='REV $PRPSHEET:"Revision"', position=[30, 30])
            await c.call("save_document")
            what = dict(description="FIRST", approved_by="QA", exports=["step", "stl", "pdf"], step_ap="214")
            dry = await c.call("release", revision="A", dry_run=True, **what)
            assert dry["ready"] and (dry["part_no"], dry["configuration"]) == ("BRK-1-002", "-002")
            done = await c.call("release", revision="A", **what)
            folder = Path(done["folder"])
            assert done["configuration"] == "-002" and stl_size(folder / "BRK-1-002_A.stl") == pytest.approx([60, 20, 40], abs=1e-3)
            step = next(f for f in done["files"] if f["file"].endswith(".step"))
            assert (step["step_protocol"], step["solids"]) == ("AP214", 1)
            assert "REV A" in raw(_sheet_texts)
            await c.call("activate_document", name="brk.sldprt")
            assert (await c.call("bounding_box"))["size"][1] == pytest.approx(10)  # -001 is active again
            props = {n: (await c.call("custom_properties", configuration=n))["properties"].get("Revision") for n in ("", "-001", "-002")}
            assert props == {"": None, "-001": None, "-002": "A"}
            status = await c.call("release_status")
            assert status["active"]["state"] == "not released" and status["active"]["part_no"] == "BRK-1-001" and status["active"]["file_released_as"] == "BRK-1-002 A"
            done = await c.call("release", revision="A", **(what | {"exports": ["stl"]}))
            assert done["part_no"] == "BRK-1-001" and stl_size(Path(done["folder"]) / "BRK-1-001_A.stl") == pytest.approx([60, 10, 40], abs=1e-3)

            await c.call("set_dimensions", values={"D1@Boss-Extrude1": 33})
            closed = await c.call("close_document", name="brk.sldprt")
            assert closed["discarded_changes"] is False and "brk.SLDPRT is still used by brk-002.SLDDRW" in closed["note"]
            closed = await c.call("close_document", name="brk-002.slddrw")
            assert "brk.SLDPRT, loaded only for this document, had unsaved changes" in closed["note"]
            await c.call("open_document", path="brk.sldprt")
            assert (await c.call("bounding_box"))["size"][1] == pytest.approx(10)  # now they are gone
        finally:
            close_all(tmp_path)

    run(tmp_path, body)


def test_a_step_file_holds_solids_whatever_the_options(tmp_path: Path):
    """The user's options for curves in place of solids and for a file per component do not reach an export."""

    async def body(c: Session):
        await block(c, 20, 20, 5)
        await c.call("save_document", path="plate.sldprt")
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="plate.sldprt", fix=True)
            await c.call("insert_component", path="plate.sldprt", position=[50, 0, 0])
            await c.call("save_document", path="top.sldasm")
            for ap in ("auto", "214"):
                before = set(tmp_path.rglob("*"))
                out = await c.call("export", path=f"{ap}.step", step_ap=ap)
                assert out["solids"] >= 1 and set(tmp_path.rglob("*")) - before == {tmp_path / f"{ap}.step"}, out
        finally:
            close_all(tmp_path)

    def options(sw, *values):
        C, app = sw.C, sw.app
        was = app.GetUserPreferenceIntegerValue(C.swStepExportPreference), app.GetUserPreferenceToggle(C.swStepExportAtomicSave)
        if values:
            app.SetUserPreferenceIntegerValue(C.swStepExportPreference, values[0])
            app.SetUserPreferenceToggle(C.swStepExportAtomicSave, values[1])
        return was

    was = raw(options)
    try:
        raw(lambda sw: options(sw, 1, True))
        run(tmp_path, body)
        assert raw(options) == (1, True)
    finally:
        raw(lambda sw: options(sw, *was))


def test_an_exploded_assembly_goes_out_as_assembled(tmp_path: Path):
    """Two blocks of 20 x 10 x 20 side by side, 50 apart, are 70 x 10 x 20 (x 0 to 70, z -20 to 0); the second one is shown 100 up and 200 to
    the left. The files have the first, and the assembly is shown as it was."""

    async def body(c: Session):
        await block(c, 20, 20, 10)
        await c.call("save_document", path="plate.sldprt")
        await c.call("close_document")
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="plate.sldprt", fix=True)
            await c.call("insert_component", path="plate.sldprt", position=[50, 0, 0])
            await c.call("custom_properties", set={"PartNo": "TOP-1"})
            await c.call("exploded_view", steps=[{"components": ["plate-2"], "direction": "y", "distance": 100}, {"components": ["plate-2"], "direction": "-x", "distance": 200}])
            await c.call("save_document", path="top.sldasm")
            exploded = lambda: raw(lambda sw: bool(sw.active().IsExploded()))
            assert exploded()
            out = await c.call("export", path="a.stl", mesh={"keep_position": True})
            assert stl_box(tmp_path / "a.stl") == (pytest.approx([0, 0, -20], abs=1e-3), pytest.approx([70, 10, 0], abs=1e-3)), out
            assert "moved_mm" not in out and "the file has it as assembled" in out["note"] and exploded()
            for name in ("a.step", "a.x_t"):
                out = await c.call("export", path=name, step_ap="214")
                assert "the file has it as assembled" in out["note"] and exploded(), name
            done = await c.call("release", revision="A", description="FIRST", approved_by="QA", exports=["stl", "x_t"])
            assert stl_size(Path(done["folder"]) / "TOP-1_A.stl") == pytest.approx([70, 10, 20], abs=1e-3)
            assert sum("the file has it as assembled" in w for w in done["warnings"]) == 2 and exploded()
        finally:
            close_all(tmp_path)
        for name in ("a.step", "a.x_t"):
            box = await imported_box(c, name)
            assert (box["min"], box["size"]) == (pytest.approx([0, 0, -20], abs=1e-3), pytest.approx([70, 10, 20], abs=1e-3)), name

    run(tmp_path, body)


def test_a_release_lies_on_the_models_origin(tmp_path: Path):
    """The user's export options name CS1, at (100, 0, 0) from the origin: an export says so, a release does not follow it. The block is at
    x 0 to 20, y 0 to 10, z -20 to 0, and in CS1 100 further left."""

    def option(sw, *value):
        was = sw.app.GetUserPreferenceStringValue(sw.C.swExportOutputCoordinateSystem)
        if value:
            sw.app.SetUserPreferenceStringValue(sw.C.swExportOutputCoordinateSystem, value[0])
        return was

    async def body(c: Session):
        await block(c, 20, 20, 10)
        try:
            await c.call("coordinate_system", origin=[100, 0, 0], name="CS1")
            await c.call("custom_properties", set={"PartNo": "BRK-1"})
            await c.call("save_document", path="brk.sldprt")
            raw(lambda sw: option(sw, "CS1"))
            assert raw(option) == "CS1"
            out = await c.call("export", path="a.stl", mesh={"keep_position": True})
            assert "name CS1 as the output coordinate system" in out["warning"]
            assert out["moved_mm"] == pytest.approx([-100, 0, 0]) and "Pass mesh=" not in out["note"], out
            done = await c.call("release", revision="A", description="FIRST", approved_by="QA", exports=["step", "x_t", "stl"], step_ap="214")
            assert raw(option) == "CS1" and not [w for w in done.get("warnings", []) if "coordinate system" in w]
        finally:
            close_all(tmp_path)
        folder = Path(done["folder"])
        assert stl_box(folder / "BRK-1_A.stl")[0] == pytest.approx([0, 0, -20], abs=1e-3)
        for kind in ("step", "x_t"):
            assert (await imported_box(c, str(folder / f"BRK-1_A.{kind}")))["min"] == pytest.approx([0, 0, -20], abs=1e-3), kind

    was = raw(option)
    try:
        run(tmp_path, body)
    finally:
        raw(lambda sw: option(sw, was))


def test_ap242_and_the_users_output_frame(tmp_path: Path):
    """The user's export options name CS1, at (100, 0, 0) from the origin, and the block is at x 0 to 20. Whether publishing AP242 follows
    that is not documented: the file, read in again, has to lie where the warning says. Needs an MBD licence."""
    key = lambda sw: sw.C.swExportOutputCoordinateSystem
    failed = []

    async def body(c: Session):
        await block(c, 20, 20, 10)
        try:
            await c.call("coordinate_system", origin=[100, 0, 0], name="CS1")
            raw(lambda sw: sw.app.SetUserPreferenceStringValue(key(sw), "CS1"))
            try:
                said = (await c.call("export", path="a.step", step_ap="242"))["warning"]
            except AssertionError as e:
                failed.append(str(e))
                return
        finally:
            await c.call("close_document", save=False)
        at = (await imported_box(c, "a.step"))["min"][0]
        assert "could not be read back" not in said and at == pytest.approx(0 if "did not follow that" in said else -100, abs=1e-3), (at, said)

    was = raw(lambda sw: sw.app.GetUserPreferenceStringValue(key(sw)))
    try:
        run(tmp_path, body)
    finally:
        raw(lambda sw: sw.app.SetUserPreferenceStringValue(key(sw), was))
    if failed:
        assert "needs the SOLIDWORKS MBD licence" in failed[0], failed[0]
        pytest.skip(failed[0])


def test_reading_properties_leaves_the_configuration(tmp_path: Path):
    """Of a file as it is opened, whose other configuration was not active yet. One part number in two configurations, both on the drawing
    and both stamped: the files are those of the active one, 10 high and not 30."""

    async def body(c: Session):
        await block(c, 20, 20, 10)
        await c.call("save_document", path="brk.sldprt")
        await c.call("configuration_table", rows=[{"config": n, "dimensions": {"D1@Boss-Extrude1": h}, "properties": {"PartNo": "BRK-1", "Revision": "-"}} for n, h in (("-001", 10), ("-002", 30))])
        await c.call("configurations", action="activate", name="-001")
        await c.call("save_document")
        await c.call("close_document")
        await c.call("open_document", path="brk.sldprt")
        try:
            active = lambda: raw(lambda sw: sw.cast(sw.active("part").ConfigurationManager.ActiveConfiguration, "IConfiguration").Name)
            assert (await c.call("custom_properties", configuration="-002"))["properties"]["PartNo"] == "BRK-1" and active() == "-001"
            table = await c.call("configuration_table", columns=["$PRP@PartNo"])
            assert {r["config"]: r["$PRP@PartNo"] for r in table["configurations"]} == {"Default": None, "-001": "BRK-1", "-002": "BRK-1"} and active() == "-001"
            await c.call("create_drawing", sheet="A3", isometric=False, configuration="-001", save_as="brk.slddrw")
            await c.call("add_view", orientation="isometric", configuration="-002")
            await c.call("save_document")
            done = await c.call("release", revision="A", description="FIRST", approved_by="QA", exports=["stl", "x_t"])
            assert done["configuration"] == "-001" and stl_size(Path(done["folder"]) / "BRK-1_A.stl") == pytest.approx([20, 10, 20], abs=1e-3)
            await c.call("activate_document", name="brk.sldprt")
            assert active() == "-001"
        finally:
            close_all(tmp_path)

    run(tmp_path, body)


def test_a_release_tells_what_the_revision_block_leaves_out(tmp_path: Path):
    """A block on the other sheet of the drawing with titles and columns of a company's own: ECO NO. before a description under another title, a
    status, in which revision A is APPROVED, and who checked in the column that was the one for who approved. J. SMITH goes under APPROVED BY
    with B. Then the block has no such column, as those of some companies, and a hidden one: that is told, and the others stay empty. So is
    what could be under either of two titles. No tool makes, hides or deletes a column."""
    table = lambda sw: sw.cast(sw.cast(sw.drawing(sw.active("drawing")).Sheet("Sheet1"), "ISheet").RevisionTable, "ITableAnnotation")

    def add_columns(sw):
        ta = table(sw)
        at = ta.ColumnCount - 1
        ta.SetText(1, at, "CHECKED")
        ta.SetText(1, 2, "DESCRIPTION OF CHANGE")
        assert ta.InsertColumn2(sw.C.swTableItemInsertPosition_Last, 0, "APPROVED BY", sw.C.swInsertColumn_DefaultWidth)
        assert ta.InsertColumn2(sw.C.swTableItemInsertPosition_Before, at, "STATUS", sw.C.swInsertColumn_DefaultWidth)
        ta.SetText(ta.RowCount - 1, at, "APPROVED")
        assert ta.InsertColumn2(sw.C.swTableItemInsertPosition_Before, 2, "ECO NO.", sw.C.swInsertColumn_DefaultWidth)

    def drop_approved(sw):
        ta = table(sw)
        at = ta.ColumnCount - 1
        ta.SetText(1, at, "SIGNATURE")
        assert ta.DeleteColumn(at - 1)
        ta.SetColumnHidden(0, True)

    def last_row(sw):
        ta = table(sw)
        return [ta.Text2(ta.RowCount - 1, k, False) for k in range(ta.ColumnCount)]

    async def body(c: Session):
        await block(c, 20, 20, 10)
        await c.call("custom_properties", set={"PartNo": "BRK-1"})
        await c.call("save_document", path="brk.sldprt")
        try:
            await c.call("create_drawing", sheet="A3", isometric=False, annotations=False, save_as="brk.slddrw")
            await c.call("drawing_table", kind="revision", revisions=[{"rev": "A", "description": "FIRST", "approved": "QA"}])
            raw(add_columns)
            assert raw(last_row)[1:4] + raw(last_row)[5:] == ["A", "", "FIRST", "APPROVED", "QA", ""]
            await c.call("sheets", action="add", name="Sheet2")
            await c.call("save_document")
            what = dict(description="HOLE WAS 6.0", approved_by="J. SMITH", exports=["pdf"])
            done = await c.call("release", revision="B", **what)
            assert done["revision_table"] == "added" and not [w for w in done.get("warnings", []) if "column" in w or "could not be checked" in w], done
            assert raw(last_row)[1:4] + raw(last_row)[5:] == ["B", "", "HOLE WAS 6.0", "", "", "J. SMITH"]
            raw(drop_approved)
            lost = "The revision block of brk.SLDDRW has no column for approved, so that is not shown."
            assert lost in (await c.call("release", dry_run=True, revision="C", **what))["warnings"]
            done = await c.call("release", revision="C", **what)
            assert done["revision_table"] == "added" and lost in done["warnings"] and not [w for w in done["warnings"] if "could not be checked" in w]
            assert raw(last_row)[:3] + raw(last_row)[4:] == ["C", "", "HOLE WAS 6.0", "", ""]
            raw(lambda sw: table(sw).SetText(1, 2, "REMARK"))
            assert any("could be the one for description (REMARK, SIGNATURE), so none" in w for w in (await c.call("release", dry_run=True, revision="D", **what))["warnings"])
            assert raw(lambda sw: sw.cast(sw.drawing(sw.active("drawing")).GetCurrentSheet(), "ISheet").GetName()) == "Sheet2"
        finally:
            close_all(tmp_path)

    run(tmp_path, body)


def test_closing_tells_what_is_lost(tmp_path: Path):
    """A property alone is an unsaved change too, and a part that an assembly uses keeps its changes until that is closed."""

    async def body(c: Session):
        await block(c, 20, 20, 5)
        await c.call("save_document", path="plate.sldprt")
        await c.call("custom_properties", set={"PartNo": "P-1"})
        assert (await c.call("close_document"))["discarded_changes"] is True
        await c.call("open_document", path="plate.sldprt")
        assert "PartNo" not in (await c.call("custom_properties"))["properties"]
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="plate.sldprt", fix=True)
            await c.call("save_document", path="top.sldasm")
            await c.call("activate_document", name="plate.sldprt")
            await c.call("set_dimensions", values={"D1@Boss-Extrude1": 9})
            closed = await c.call("close_document", name="plate.sldprt")
            assert closed["discarded_changes"] is False and "plate.SLDPRT is still used by top.SLDASM" in closed["note"], closed
            await c.call("rebuild")
            assert (await c.call("bounding_box"))["size"][1] == pytest.approx(9)  # the assembly shows the change
            closed = await c.call("close_document", name="top.sldasm", save=True)
            assert "plate.SLDPRT, loaded only for this document, had unsaved changes" in closed["note"], closed
            await c.call("open_document", path="plate.sldprt")
            assert (await c.call("bounding_box"))["size"][1] == pytest.approx(5)
        finally:
            close_all(tmp_path)

    run(tmp_path, body)


def _sheet_texts(sw):
    views = [v for on_sheet in sw.drawing(sw.active("drawing")).GetViews() for v in sw.cast_all(list(on_sheet), "IView")]
    notes = [a for v in views for a in sw.cast_all(v.GetAnnotations() or [], "IAnnotation") if a.GetType() == sw.C.swNote]
    return [sw.cast(a.GetSpecificAnnotation(), "INote").GetText() for a in notes]


def close_all(folder: Path) -> None:
    """Close the documents of a test, those that show others first."""

    def close(sw):
        for kind in (3, 2, 1):
            for path in [d.GetPathName() for d in sw.cast_all(sw.app.GetDocuments() or [], "IModelDoc2") if d.GetType() == kind]:
                if folder in Path(path).parents:
                    sw.app.CloseDoc(path)

    raw(close)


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
        opened = await c.call("open_document", path="itar.sldasm")
        try:
            assert [Path(p).name.lower() for p in opened["missing_files"]] == ["itar.sldprt"] and "Files are missing" in opened["warning"]
            assert "The export goes out without them" in (await c.call("export", path="without.png"))["warning"]
            assert "its file is missing" in await c.fails("release", revision="A", description="FIRST", approved_by="QA", exports=["step"])
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_an_export_names_envelopes_and_what_is_hidden(tmp_path: Path):
    """SolidWorks writes envelopes into a model file and leaves out what is hidden, except the hidden bodies of a part in Parasolid."""

    def envelope(sw):
        doc = sw.active("assembly")
        assert sw.cast(doc.Extension, "IModelDocExtension").SelectByID2(f"room-1@{doc.GetTitle().removesuffix('.SLDASM')}", "COMPONENT", 0, 0, 0, False, 0, None, 0)
        return sw.assembly(doc).CompConfigProperties5(sw.C.swComponentFullyResolved, sw.C.swComponentRigidSolving, True, False, "", True, True)

    async def body(c: Session):
        await block(c, 20, 20, 20)
        await c.call("start_sketch", on="plane:Top")
        await c.call("sketch", entities=[{"type": "rectangle", "corner1": [100, 0], "corner2": [120, 20]}])
        await c.call("finish_sketch")
        await c.call("extrude", depth=40, merge=False)
        await c.call("save_document", path="two.sldprt")
        assert "warning" not in await c.call("export", path="two.step")
        tall = next(b["name"] for b in (await c.call("list_bodies"))["bodies"] if b["volume_mm3"] > 10000)
        raw(lambda sw: next(b for b in sw.cast_all(sw.part(sw.active("part")).GetBodies2(0, False), "IBody2") if b.Name == tall).HideBody(True))
        for name, hidden in (("shown.step", True), ("all.x_t", False)):
            out = await c.call("export", path=name)
            assert (f"Hidden and so not in the file: {tall}." if hidden else f"The file also has what is hidden: {tall}.") in out["warning"], out
            assert (await imported_box(c, name))["size"] == pytest.approx([20, 20, 20] if hidden else [120, 40, 20], abs=0.01)
        await c.call("save_document")
        await block(c, 300, 200, 100)
        await c.call("save_document", path="room.sldprt")
        await block(c, 10, 10, 10)
        await c.call("save_document", path="pin.sldprt")
        await c.call("new_document", kind="assembly")
        for name in ("two", "room", "pin"):
            await c.call("insert_component", path=f"{name}.sldprt")
        await c.call("save_document", path="cell.sldasm")
        raw(envelope)
        await c.call("edit_component", components=["pin-1"], action="hide")
        for name in ("cell.step", "cell.stl", "cell.wrl"):
            out = await c.call("export", path=name)
            assert "The file also has room-1: an envelope" in out["warning"] and f"not in the file: pin-1, {tall} in two-1." in out["warning"], out
            assert name != "cell.wrl" or "size_mm" not in out, out
        assert max(stl_size(tmp_path / "cell.stl")) >= 300
        await c.call("edit_component", components=["room-1"], action="hide")
        out = await c.call("export", path="cell.stl")
        assert "room-1" not in out["warning"] and stl_size(tmp_path / "cell.stl") == pytest.approx([20, 20, 20], abs=0.01), out

    run(tmp_path, body)
