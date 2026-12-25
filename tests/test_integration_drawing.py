"""Drawings and GD&T against a real SolidWorks: what the drawing shows is read back and compared with numbers."""

from __future__ import annotations

from pathlib import Path

import pytest
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()


def solidworks(read):
    """read(SW) in this process, for facts about the drawing that no tool reports."""
    from solidworks_mcp.com import SW, on_com

    return on_com(lambda: read(SW))


def sheet_notes(SW) -> dict[str, int]:
    """Text of every note on the active sheet itself, with its owner (0 a view, 1 the sheet, 2 the sheet format)."""
    n = SW.cast(SW.drawing(SW.active("drawing")).GetFirstView(), "IView").GetFirstNote()
    out = {}
    while n is not None:
        n = SW.cast(n, "INote")
        out[n.GetText()] = SW.cast(n.GetAnnotation(), "IAnnotation").OwnerType
        n = n.GetNext()
    return out


def drawing_view(SW, name: str):
    v = SW.cast(SW.drawing(SW.active("drawing")).GetFirstView(), "IView")
    while v.Name != name:
        v = SW.cast(v.GetNextView(), "IView")
    return v


def side_shown(SW, view: str) -> str:
    """Whether a side view shows the part's right side (the model's X axis points at the viewer) or its left."""
    x_axis = list(SW.cast(drawing_view(SW, view).ModelToViewTransform, "IMathTransform").ArrayData)[:3]
    return "right" if x_axis[2] > 0.9 else "left" if x_axis[2] < -0.9 else str(x_axis)


def sketch_lines(SW, view: str) -> int:
    """Lines and circles drawn in a view."""
    sk = drawing_view(SW, view).GetSketch()
    return len(SW.cast(sk, "ISketch").GetSketchSegments() or []) if sk is not None else 0


async def block(c: Session, w: float, d: float, h: float, x: float = 0, y: float = 0):
    """A w x d x h block with a corner at (x, y) on the Top plane, its length and width dimensioned (not a square, of which
    one side is driven)."""
    await c.call("new_document", kind="part")
    await c.call("start_sketch", on="plane:Top")
    await c.call("sketch", entities=[{"type": "rectangle", "corner1": [x, y], "corner2": [x + w, y + d]}])
    await c.call("modify_sketch", operations=[{"op": "dimension", "items": ["seg:0"], "value": w}, {"op": "dimension", "items": ["seg:1"], "value": d}])
    await c.call("finish_sketch")
    await c.call("extrude", depth=h)


def overlap(a, b, gap=0.0):
    return a[0] < b[2] + gap and b[0] < a[2] + gap and a[1] < b[3] + gap and b[1] < a[3] + gap


def test_frames_notes_and_projection(tmp_path: Path):
    """Two faces with the same frame both show it; the projection asked for is the sheet's; a note on the sheet is not
    taken for the title block, belongs to the sheet after work in a view, and new views and tables keep clear of it."""

    async def body(c: Session):
        await block(c, 120, 80, 12, -60, -40)
        await c.call("start_sketch", on="face@0,12,0")
        await c.call("sketch", entities=[{"type": "circle", "center": [50, 0], "diameter": 10}])
        await c.call("finish_sketch")
        await c.call("extrude", depth=6)  # a boss at the right end, to tell the views from the left and the right
        for face in ("face@0,12,0", "face@0,0,0"):
            assert (await c.call("add_geometric_tolerance", face=face, characteristic="flatness", tolerance=0.05))["feature_control_frame"] == "|flatness|0.05|"
        await c.call("add_datum", face="face@-60,6,0", label="B")
        await c.call("save_document", path="twin.sldprt")
        try:
            for projection, shown in (("third", "right"), ("first", "left")):
                d = await c.call("create_drawing", sheet="A3", sheet_format="iso", projection=projection, scale="1:2", isometric=False)
                assert d["projection"] == projection and d["scale"] == "1:2"
                assert d["annotations"]["gdt_annotations"] == 3 and d["annotations"]["duplicates_removed"] > 0  # both frames and the datum
                new = (await c.call("projected_view", view=d["views"][0]["name"], direction="right", gap=60))["view"]
                assert solidworks(lambda SW, v=new: side_shown(SW, v)) == shown
                if projection == "third":
                    await c.call("close_document")
            tb = d["title_block_mm"]
            await c.call("detail_view", view=d["views"][1]["name"], center=[50, 18, 0], radius=8, scale="1:1")
            text = "UNLESS OTHERWISE SPECIFIED: BREAK SHARP EDGES 0.2-0.5"
            await c.call("add_note", text=text, position=[30, 280])
            owners = solidworks(sheet_notes)
            assert owners[text] == 1 and set(owners.values()) == {1, 2}  # the sheet's, not the view's worked in before
            table = await c.call("drawing_table", kind="general", cells=[["A", "B"], ["1", "2"]])
            b = table["box_mm"]
            assert abs(b[2] - tb[2]) < 1 and not overlap(b, tb), (b, tb)  # above the title block, as without the note
            note = [30, 270, 150, 282]
            extra = await c.call("add_view", orientation="top", scale="1:2")
            assert not overlap(extra["outline_mm"], note) and "warning" not in extra
            assert extra["model"].lower() == "twin.sldprt" and extra["configuration"]
        finally:
            await c.call("close_document")
            await c.call("close_document", name="twin.SLDPRT")

    run(tmp_path, body)


def test_inch_part_and_its_drawing(tmp_path: Path):
    """An inch part of a custom unit system: frame, target and table values are inches, and so are the drawing's; a frame
    with a wrong datum in its lower segment leaves nothing on the part."""

    async def body(c: Session):
        await block(c, 50.8, 25.4, 12.7)
        await c.call("configuration_table", rows=[{"config": "-001", "dimensions": {"D1@Sketch1": 50.8}}, {"config": "-002", "dimensions": {"D1@Sketch1": 76.2}}])
        await c.call("configurations", action="activate", name="-001")  # the last one added is active

        def custom_inches(SW):
            ext = SW.cast(SW.active("part").Extension, "IModelDocExtension")
            C = SW.C
            for pref, value in ((C.swUnitSystem, C.swUnitSystem_Custom), (C.swUnitsLinear, C.swINCHES), (C.swUnitsLinearDecimalPlaces, 3)):
                ext.SetUserPreferenceInteger(pref, 0, value)

        solidworks(custom_inches)
        assert "Datums on it now: none" in await c.fails("add_geometric_tolerance", face="face@50.8,6,-12", characteristic="perpendicularity",
                                                         tolerance=0.1, datums=["A"])  # SolidWorks would leave the frame empty
        await c.call("add_datum", face="face@25,0,-12", label="A")
        await c.call("add_datum", face="face@25,6,0", label="B")
        assert "on the model already" in await c.fails("add_datum", face="face@0,6,-12", label="b")
        assert "no datum letter" in await c.fails("add_datum", face="face@0,6,-12", label="O")
        pos = await c.call("add_geometric_tolerance", face="face@50.8,6,-12", characteristic="position", tolerance=0.254, datums=["A", "B(M)"],
                           diameter_zone=True, composite={"tolerance": 0.127, "datums": ["A"]}, projected_zone=12.7)
        assert pos["feature_control_frame"] == "|position|Ø.01|A|B(M)" and pos["unit"] == "in" and pos["composite_lower"] == "|position|Ø.005|A"
        for wrong in ({"tolerance": 0.05, "datums": ["A(P)"]}, {"tolerance": 0.05, "material_condition": "m"}):
            await c.fails("add_geometric_tolerance", face="face@0,6,-12", characteristic="position", tolerance=0.1, composite=wrong)
        await c.fails("add_geometric_tolerance", face="face@0,6,-12", characteristic="position", tolerance=0.1, datums=["A", "B", "C", "D"])
        target = await c.call("add_datum_target", face="face@25,12.7,-12", at=[25, 12.7, -12], label="A1", shape="circle", size=[6.35])
        assert target["size_shown"] == ".25 in"

        def frame_texts(SW):
            out, a = [], SW.active("part").GetFirstAnnotation2()
            while a is not None:
                a = SW.cast(a, "IAnnotation")
                if a.GetType() == SW.C.swGTol:
                    gt = SW.cast(a.GetSpecificAnnotation(), "IGtol")
                    out.append(" ".join(gt.GetTextAtIndex(i) for i in range(gt.GetTextCount())))
                a = a.GetNext3()
            return out

        # one, for the refused ones left nothing
        assert solidworks(frame_texts) == ["<IGTOL-POSI> <MOD-DIAM> .01 <MOD-PTZ> .5 A B <MOD-MMC> <IGTOL-POSI> <MOD-DIAM> .005 A"]
        await c.call("save_document", path="inch.sldprt")
        try:
            await c.call("create_drawing", isometric=False, annotations=False)

            def units(SW):
                ext = SW.cast(SW.active("drawing").Extension, "IModelDocExtension")
                return ext.GetUserPreferenceInteger(SW.C.swUnitsLinear, 0), ext.GetUserPreferenceInteger(SW.C.swUnitsLinearDecimalPlaces, 0)

            assert solidworks(units) == (3, 3)  # inches, three places
            table = await c.call("drawing_table", kind="general", dimensions={"D1@Sketch1": "L"}, configurations=["-001", "-002"])
            assert table["cells"] == [["CONFIG", "L"], ["-001", "2"], ["-002", "3"]] and table["unit"] == "in"
        finally:
            await c.call("close_document")
            await c.call("close_document", name="inch.SLDPRT")

    run(tmp_path, body)


def test_views_placed_labelled_and_taken_back(tmp_path: Path):
    """Refused drawings, sheets and views leave nothing behind; views get the gap, the position and the letter asked for."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        await c.call("start_sketch", on="plane:Top")
        await c.call("sketch", entities=[{"type": "polyline", "closed": True, "points": [[0, 0], [60, 0], [60, 20], [30, 40], [0, 40]]}])
        await c.call("finish_sketch")
        await c.call("extrude", depth=20)
        await c.call("save_document", path="wedge.sldprt")
        try:
            async def documents():
                return [d["title"].lower() for d in (await c.call("sw_info"))["documents"]]

            alone = await documents()
            assert "A4V" in await c.fails("create_drawing", sheet="A4", sheet_format="iso")
            (tmp_path / "small.slddrt").write_bytes(b"not a format")
            await c.fails("create_drawing", sheet="A3", sheet_format="small.slddrt")
            assert await documents() == alone  # and the part is active again:
            d = await c.call("create_drawing", sheet="A2", isometric=False, annotations=False, scale="1:1", save_as="wedge.slddrw")
            assert d["drawing"].lower().startswith("wedge") and Path(d["saved"]).exists()
            front, top = d["views"][0]["name"], d["views"][1]["name"]
            size = {v["name"]: v["outline_mm"] for v in d["views"]}

            async def views():
                return [v["name"] for v in (await c.call("drawing_views"))["views"]]

            # a sheet whose format does not load is gone again, and its name is free
            await c.fails("sheets", action="add", name="Two", sheet_format="small.slddrt")
            assert (await c.call("sheets"))["sheets"] == ["Sheet1"] and (await c.call("sheets"))["active"] == "Sheet1"

            before = await views()
            assert "must look like" in await c.fails("add_view", orientation="front", scale="0.5")
            assert "Default" in await c.fails("add_view", orientation="front", configuration="-03")
            assert "must look like" in await c.fails("detail_view", view=front, center=[20, 10, 0], radius=5, scale="2")
            assert "does not pass through" in await c.fails("section_view", view=front, offset=300)
            assert "lies outside" in await c.fails("breakout_section", view=front, center=[500, 10, 0], radius=5, depth=5)
            assert "cut no material" in await c.fails("breakout_section", view=top, center=[56, 20, -37], radius=2, depth=5)  # beside the slope
            assert await views() == before
            for v in (front, top):  # nothing drawn is left, nor a cutting line without its view
                assert solidworks(lambda SW, v=v: sketch_lines(SW, v)) == 0
                assert solidworks(lambda SW, v=v: [len(drawing_view(SW, v).GetSectionLines() or []), len(drawing_view(SW, v).GetBreakOutSections() or [])]) == [0, 0]

            first = await c.call("section_view", view=top)
            second = await c.call("section_view", view=top, offset=-15)
            assert (first["label"], second["label"]) == ("A", "B") and first["cut_faces"] == second["cut_faces"] == 1
            assert f"in use by {first['section_view']}" in await c.fails("detail_view", view=front, center=[20, 10, 0], radius=5, label="a")
            detail = await c.call("detail_view", view=front, center=[20, 10, 0], radius=12, scale="5:1")
            assert detail["label"] == "C" and detail["scale"] == 5
            o = detail["outline_mm"]
            others = [v["outline_mm"] for v in (await c.call("drawing_views"))["views"] if v["name"] != detail["view"]]
            assert "warning" in detail or not any(overlap(o, b) for b in others), (detail, others)

            aux = await c.call("auxiliary_view", view=top, edge="edge@45,20,-30", position=[520, 330])
            o = aux["outline_mm"]
            assert aux["label"] == "D" and aux["aligned"] is False
            assert [(o[0] + o[2]) / 2, (o[1] + o[3]) / 2] == pytest.approx([520, 330], abs=0.1)
            left = await c.call("projected_view", view=front, direction="left", gap=9)  # half as wide as its parent
            assert size[front][0] - left["outline_mm"][2] == pytest.approx(9, abs=0.1), (left, size[front])
            cut = await c.call("breakout_section", view=front, center=[30, 10, 0], radius=6, depth=10)
            assert cut["cut_faces"] > 0 and "warning" not in cut
            assert "already exists" in await c.fails("create_drawing", model="wedge.sldprt", save_as="wedge.slddrw")
        finally:
            for name in ("wedge.slddrw", "wedge.sldprt"):
                try:
                    await c.call("close_document", name=name)
                except AssertionError:
                    pass

    run(tmp_path, body)


def test_dimensions_of_configurations_and_parts(tmp_path: Path):
    """Values, arranging and references follow the configuration a view shows; equal dimension names of two parts are told
    apart; tolerances are checked before they are applied, and dimensions keep off the title block."""

    async def body(c: Session):
        await block(c, 50, 30, 10)
        await c.call("configuration_table", rows=[{"config": "-001", "dimensions": {"D1@Sketch1": 50}}, {"config": "-002", "dimensions": {"D1@Sketch1": 80}}])
        await c.call("configurations", action="activate", name="-001")
        await c.call("save_document", path="fam.sldprt")
        await block(c, 40, 20, 10)
        await c.call("save_document", path="lug.sldprt")
        await c.call("close_document")
        try:
            await c.call("activate_document", name="fam.sldprt")
            d = await c.call("create_drawing", sheet="A3", sheet_format="iso", isometric=False, annotations=False, scale="1:1")
            assert d["views"][0]["name"]
            v2 = (await c.call("add_view", orientation="top", configuration="-002", scale="1:1", position=[300, 180]))
            assert v2["configuration"] == "-002" and v2["outline_mm"][2] - v2["outline_mm"][0] > 80
            view = v2["view"]
            long = await c.call("drawing_dimension", view=view, refs=["edge@0,10,-15", "edge@80,10,-15"], orientation="horizontal")
            corner = await c.call("drawing_dimension", view=view, refs=["vertex@0,10,0", "vertex@80,10,-30"], orientation="vertical")
            assert long["value"] == pytest.approx(80) and corner["value"] == pytest.approx(30)
            o = v2["outline_mm"]
            assert long["position_mm"][1] > o[3] and corner["position_mm"][0] < o[0]  # above the view, and beside it
            listed = {r["name"]: r for r in (await c.call("view_dimensions", view=view, arrange=True))["dimensions"]}
            assert listed[long["dimension"]]["value"] == pytest.approx(80) and listed[long["dimension"]]["decimals"] == 2

            # refused as a whole, then as asked for
            name, other = long["dimension"], corner["dimension"]
            for tolerance in ({name: {"type": "bilateral", "plus": 0.1}, other: {"type": "bilateral", "plus": 0.05, "minus": -0.02}},
                              {name: {"type": "max"}, other: {"type": "fit"}}):
                await c.fails("view_dimensions", view=view, tolerance=tolerance)
                assert all("tolerance" not in r for r in (await c.call("view_dimensions", view=view))["dimensions"])
            await c.fails("view_dimensions", view=view, decimals={name: 12})
            rows = (await c.call("view_dimensions", view=view, tolerance={name: {"type": "bilateral", "upper": 0.05, "lower": 0.02}, other: {"type": "max"}},
                                 decimals={name: 3}))["dimensions"]
            got = {r["name"]: r for r in rows}
            assert got[name]["tolerance"] == {"type": "bilateral", "plus": 0.05, "minus": -0.02} and got[name]["decimals"] == 3
            assert got[other]["tolerance"] == {"type": "max"}
            await c.call("close_document")

            await c.call("new_document", kind="assembly")
            await c.call("insert_component", path="fam.sldprt", fix=True)
            await c.call("insert_component", path="lug.sldprt", position=[100, 0, 0])
            await c.call("save_document", path="two.sldasm")
            asm = await c.call("create_drawing", sheet="A2", isometric=False)
            names = {}
            for v in asm["views"]:
                for r in (await c.call("view_dimensions", view=v["name"]))["dimensions"]:
                    names[r["name"]] = (v["name"], r["value"])
            lug = next(n for n in names if n.startswith("D1@Sketch1@lug"))
            fam = next(n for n in names if n.startswith("D1@Sketch1@fam"))
            assert names[lug][1] == pytest.approx(40) and names[fam][1] == pytest.approx(50), names
            view = names[lug][0]
            assert "of several parts" in await c.fails("view_dimensions", view=view, decimals={"D1@Sketch1": 1})
            rows = (await c.call("view_dimensions", view=view, tolerance={lug: {"type": "symmetric", "plus": 0.2}}))["dimensions"]
            assert {r["name"]: "tolerance" in r for r in rows if r["name"] in (lug, fam)} == {lug: True, fam: False}
        finally:
            for name in ("Draw", "two.SLDASM", "fam.SLDPRT", "lug.SLDPRT"):
                try:
                    await c.call("close_document", **({} if name == "Draw" else {"name": name}))
                except AssertionError:
                    pass

    run(tmp_path, body)


def test_tables_and_components(tmp_path: Path):
    """A table that fails is taken off again; a BOM names the parts without a part number, and finds numbers kept per
    configuration; the hole table's datum and the finish symbol are where the component is."""

    async def body(c: Session):
        await block(c, 60, 40, 10)
        await c.call("hole", size="Ø6.6", fastener="drill", positions=[[15, 10, -10], [45, 10, -10], [45, 10, -30]])
        await c.call("custom_properties", set={"PartNo": "PLT-100"}, configuration="Default")
        await c.call("save_document", path="plate.sldprt")
        await c.call("close_document")
        await block(c, 20, 15, 5)
        await c.call("save_document", path="shim.sldprt")
        await c.call("close_document")
        await block(c, 20, 10, 5)
        await c.call("custom_properties", set={"PartNo": "LUG-200"})
        await c.call("save_document", path="lug.sldprt")
        await c.call("close_document")
        await c.call("new_document", kind="assembly")
        await c.call("insert_component", path="plate.sldprt", position=[200, 0, 0], fix=True)
        await c.call("insert_component", path="lug.sldprt", position=[0, 0, 0])
        await c.call("insert_component", path="shim.sldprt", position=[100, 0, 0])
        await c.call("save_document", path="set.sldasm")
        try:
            top_face = "face@plate-1/230,10,-20"  # the plate is 60 x 10 x 40, with its corner at 200, 0, 0
            await c.call("add_surface_finish", face=top_face, roughness="Ra 1.6")

            def finish_at(SW):
                a = SW.active("assembly").GetFirstAnnotation2()
                while a is not None:
                    a = SW.cast(a, "IAnnotation")
                    if a.GetType() == SW.C.swSFSymbol:
                        return [p * 1000 for p in a.GetPosition()]
                    a = a.GetNext3()

            at = solidworks(finish_at)
            assert 200 < at[0] < 260 and 10 < at[1] < 60 and -41 < at[2] < 1, at  # just above the face, in its annotation view's plane

            d = await c.call("create_drawing", sheet="A2", isometric=False, annotations=False)
            front, top = d["views"][0]["name"], d["views"][1]["name"]
            assert "needs a 'rev'" in await c.fails("drawing_table", kind="revision", revisions=[{"description": "INITIAL RELEASE"}])
            big = [["x" * 40] * 8] * 60  # no room for it
            assert "no free space" in await c.fails("drawing_table", kind="general", cells=big)
            hole = {"kind": "hole", "view": top, "face": top_face}
            assert "is empty" in await c.fails("drawing_table", **{**hole, "face": "face@lug-1/10,5,-5"})

            def tables(SW):
                sheet = SW.cast(SW.drawing(SW.active("drawing")).GetFirstView(), "IView")
                return len(sheet.GetTableAnnotations() or [])

            assert solidworks(tables) == 0
            rev = await c.call("drawing_table", kind="revision", revisions=[{"rev": "A", "description": "INITIAL RELEASE"}])
            assert rev["rows"][-1][1:3] == ["A", "INITIAL RELEASE"] and rev["row_count"] == len(rev["rows"])

            holes = await c.call("drawing_table", **hole, origin="260,10,0")
            assert holes["origin_mm"] == pytest.approx([260, 10, 0]) and holes["row_count"] == 4
            assert sorted({abs(float(r[1])) for r in holes["rows"][1:]}) == [15, 45]

            bom = await c.call("drawing_table", kind="bom", view=front, balloons=False)
            assert bom["part_number_from"] == "PartNo" and sorted(r[1] for r in bom["rows"][1:]) == ["", "LUG-200", "PLT-100"]
            assert "shim" in bom["warning"] and "1 of 3" in bom["warning"]
        finally:
            for name in (None, "set.SLDASM"):  # the drawing, if it got that far
                try:
                    await c.call("close_document", **({"name": name} if name else {}))
                except AssertionError:
                    pass

    run(tmp_path, body)
