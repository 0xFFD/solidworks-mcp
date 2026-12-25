"""Drawings and GD&T against a real SolidWorks: what the drawing shows is read back and compared with numbers."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()


def solidworks(read):
    """read(SW) in this process, for facts about the drawing that no tool reports."""
    from solidworks_mcp.com import SW, on_com

    return on_com(lambda: read(SW))


def note_list(SW) -> list[tuple[str, int]]:
    """Text of every note on the active sheet itself, with its owner (0 a view, 1 the sheet, 2 the sheet format)."""
    n = SW.cast(SW.drawing(SW.active("drawing")).GetFirstView(), "IView").GetFirstNote()
    out = []
    while n is not None:
        n = SW.cast(n, "INote")
        out.append((n.GetText(), SW.cast(n.GetAnnotation(), "IAnnotation").OwnerType))
        n = n.GetNext()
    return out


def sheet_notes(SW) -> dict[str, int]:
    return dict(note_list(SW))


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
            assert "lies outside" in await c.fails("detail_view", view=front, center=[500, 10, 0], radius=5)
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
            assert cut["cut_faces"] == 1 and "warning" not in cut
            deeper = await c.call("breakout_section", view=front, center=[30, 10, 0], radius=8, depth=15)
            assert deeper["cut_faces"] == 1 and "warning" not in deeper  # its floor, for that of the first
            for miss in ({"center": [30, 10, 0], "radius": 5, "depth": 8}, {"center": [30, 10, 0], "radius": 5, "depth": 15}):  # all gone already
                assert "cut no material" in await c.fails("breakout_section", view=front, **miss)
            assert solidworks(lambda SW: len(drawing_view(SW, front).GetBreakOutSections() or [])) == 2
            blank = await c.call("detail_view", view=front, center=[10, 10, 0], radius=4)
            assert "no edge" in blank["warning"] and "no edge" not in detail.get("warning", "")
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
            lug = await c.call("add_view", orientation="top", model="lug.sldprt", position=[80, 50])
            table = {"kind": "general", "dimensions": {"D1@Sketch1": "L"}}
            own = await c.call("drawing_table", **table, view=lug["view"])
            assert own["model"] == "lug.SLDPRT" and own["cells"] == [["CONFIG", "L"], ["Default", "40"]]
            rows = (await c.call("view_dimensions", view=view, tolerance={name: {"type": "bilateral", "upper": 0.05, "lower": 0.02}, other: {"type": "max"}},
                                 decimals={name: 3}))["dimensions"]
            got = {r["name"]: r for r in rows}
            assert got[name]["tolerance"] == {"type": "bilateral", "plus": 0.05, "minus": -0.02} and got[name]["decimals"] == 3
            assert got[other]["tolerance"] == {"type": "max"}
            await c.call("sheets", action="add", name="Sizes")  # without a view of its own
            family = await c.call("drawing_table", **table, configurations=["-001", "-002"])
            assert family["model"] == "fam.SLDPRT" and family["cells"] == [["CONFIG", "L"], ["-001", "50"], ["-002", "80"]]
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


async def drilled_plate(c: Session, name: str):
    """A 100 x 60 x 20 plate with Ø8 holes through it at x 12 and 88, y 12 and 48 (model z is -y), saved."""
    await block(c, 100, 60, 20)
    await c.call("start_sketch", on="face@50,20,-30")
    await c.call("sketch", coords="model", entities=[{"type": "circle", "center": [x, 20, -y], "diameter": 8} for x in (12, 88) for y in (12, 48)])
    await c.call("finish_sketch")
    await c.call("extrude", cut=True, end="through_all")


def centre(outline):
    return [(outline[0] + outline[2]) / 2, (outline[1] + outline[3]) / 2]


def test_views_edited(tmp_path: Path):
    """A view is moved, rescaled, restyled, marked and deleted, with the views that hang on it; what cannot be is refused
    and leaves the view as it was."""

    async def body(c: Session):
        await drilled_plate(c, "plate.sldprt")
        await c.call("configuration_table", rows=[{"config": "-001", "dimensions": {"D1@Sketch1": 100}}, {"config": "-002", "dimensions": {"D1@Sketch1": 140}}])
        await c.call("save_document", path="plate.sldprt")  # with -002, the last one added, active
        try:
            sized = await c.call("create_drawing", isometric=False, configuration="-001")  # imports the dimensions and chooses the scale
            shown = [r for v in sized["views"] for r in (await c.call("view_dimensions", view=v["name"]))["dimensions"] if r["name"] == "D1@Sketch1"]
            assert [r["value"] for r in shown] == pytest.approx([100]) and sized["scale"]
            await c.call("close_document")
            d = await c.call("create_drawing", sheet="A2", annotations=False, scale="1:1", center_marks=True, configuration="-001")
            front, top, right, iso = [v["name"] for v in d["views"]]
            assert d["configuration"] == "-001" and list(d["center_marks"]) == [front, top, right] and d["center_marks"][top]["center_marks"] == 4

            async def views():
                return {v["name"]: v for v in (await c.call("drawing_views"))["views"]}

            was = await views()
            assert [(v["type"], v["parent"], v["model"], v["configuration"]) for v in was.values()] == [
                ("model", None, "plate.SLDPRT", "-001"), ("projected", front, "plate.SLDPRT", "-001"), ("projected", front, "plate.SLDPRT", "-001"),
                ("model", None, "plate.SLDPRT", "-001")]

            marks = await c.call("edit_view", view=top, center_marks=["holes"])  # they are there
            assert marks["center_marks"] == {"added": 0, "total": 4}
            for added in (2, 0):  # both holes of the front row's feature that lie apart in this view; and none twice
                lines = await c.call("edit_view", view=front, centerlines=["face@12,10,-8"])
                assert lines["centerlines"] == {"added": added, "total": 2} and ("note" in lines) is (not added)
            assert "cylindrical" in await c.fails("edit_view", view=front, centerlines=["face@50,20,-30"])
            assert "end-on" in await c.fails("edit_view", view=top, centerlines=["face@12,10,-8"])

            half = await c.call("edit_view", view=front, scale="1:2", position=[200, 120], display="hidden_visible")
            assert half["scale"] == 0.5 and half["display"] == "hidden_visible" and centre(half["outline_mm"]) == pytest.approx([200, 120], abs=0.1)
            assert half["also_changed"] == [top, right] and "warning" not in half
            now = await views()
            assert centre(now[top]["outline_mm"])[0] == pytest.approx(200, abs=0.1) and now[top]["scale"] == now[right]["scale"] == 0.5
            assert now[iso] == was[iso]

            longer = await c.call("edit_view", view=front, configuration="-002")
            widths = [v["outline_mm"][2] - v["outline_mm"][0] for v in (half, longer)]
            assert widths[1] - widths[0] == pytest.approx(20, abs=0.1) and longer["configuration"] == "-002"  # 40 mm at 1:2

            now = await views()
            err = await c.fails("edit_view", view=top, position=[260, 300], scale="1:1")
            assert "aligned with " + front in err and "aligned=false" in err
            assert "Configurations: " in await c.fails("edit_view", view=iso, display="wireframe", configuration="-009")
            assert "no parent" in await c.fails("edit_view", view=iso, aligned=True)
            assert await views() == now
            free = await c.call("edit_view", view=top, position=[260, 300], aligned=False)
            assert free["aligned"] is False and centre(free["outline_mm"]) == pytest.approx([260, 300], abs=0.1)
            back = await c.call("edit_view", view=top, aligned=True)
            assert back["aligned"] is True and centre(back["outline_mm"]) == pytest.approx([centre(longer["outline_mm"])[0], 300], abs=0.1)
            on = await c.call("edit_view", view=iso, position=[200, 300], display="shaded_edges")
            assert on["overlaps"] == [top] and top in on["warning"] and on["display"] == "shaded_edges"
            on = await c.call("add_view", orientation="front", position=centre(back["outline_mm"]))
            assert top in on["warning"] and "edit_view" in on["warning"]

            cut = (await c.call("section_view", view=top, direction="horizontal"))["section_view"]
            gone = await c.call("edit_view", view=top, delete=True)
            assert gone["deleted"] == [top, cut] and gone["views"] == [front, right, iso, on["view"]]
        finally:
            await c.call("close_document")
            await c.call("close_document", name="plate.SLDPRT")

    run(tmp_path, body)


def test_callouts_of_holes_with_a_chamfer(tmp_path: Path):
    """Under a chamfer of 0.7 mm the depth that SolidWorks writes begins at the bore, 19.30 for a hole 20 deep, and with one at
    both ends no edge of a hole that goes through reads THRU. Whichever edge or face is given, the sheet has the depth from
    the top, THRU for a hole that goes through, and the thread of a tapped one."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        await c.call("start_sketch", on="plane:Top")
        await c.call("sketch", entities=[{"type": "rectangle", "corner1": [0, 0], "corner2": [100, 60]}])
        await c.call("finish_sketch")
        await c.call("extrude", depth=30)
        for x, z, how in ((20, -30, {"depth": 20}), (45, -30, {"end": "through_all"}), (88, -45, {"end": "through_all"})):
            await c.call("start_sketch", on="face@5,30,-5")
            await c.call("sketch", coords="model", entities=[{"type": "circle", "center": [x, 30, z], "diameter": 10}])
            await c.call("finish_sketch")
            await c.call("extrude", cut=True, **how)
        await c.call("hole", face="face@5,30,-5", positions=[[70, 30, -30]], kind="tapped", size="M6", depth=12)
        for x, r in ((20, 5), (45, 5), (70, 2.5)):
            await c.call("chamfer", distance=0.7, edges=[f"edge@{x + r},30,-30"])
        await c.call("start_sketch", on="face@5,0,-5")  # cut from below: here the chamfer is at the end where SolidWorks writes a depth
        await c.call("sketch", coords="model", entities=[{"type": "circle", "center": [88, 0, -15], "diameter": 10}])
        await c.call("finish_sketch")
        await c.call("extrude", cut=True, end="through_all")
        await c.call("chamfer", distance=0.7, edges=["edge@93,30,-15", "edge@93,30,-45", "edge@93,0,-45"])
        await c.call("save_document", path="holes.sldprt")
        try:
            top = (await c.call("create_drawing", sheet="A3", annotations=False, isometric=False, scale="1:1"))["views"][1]["name"]
            here, apart, instead = "⌵", "does not give the chamfer ⌵Ø", "THRU stands in its place"
            for x, z, r, has, rim, bore in ((20, -30, 5, "20.00", {here}, {here}), (45, -30, 5, "THRU", {apart}, set()), (70, -30, 2.5, "M6", {apart}, set()),
                                            (88, -15, 5, "THRU", {apart}, set()), (88, -45, 5, "THRU", {apart, instead}, {instead})):
                for ref, at_chamfer in ((f"edge@{x + r + 0.7},30,{z}", True), (f"edge@{x + r},29.3,{z}", False), (f"face@{x + r + 0.35},29.65,{z}", True), (f"face@{x + r},22,{z}", False)):
                    out = await c.call("drawing_dimension", view=top, refs=[ref], kind="hole_callout")
                    assert has in out["text"] and not re.search(r"19\.30|2[89]\.[36]0", out["text"]), (ref, out)
                    assert {t for t in (apart, instead) if t in out.get("note", "")} | ({here} & set(out["text"])) == (rim if at_chamfer else bore), (ref, out)
            assert len((await c.call("view_dimensions", view=top))["dimensions"]) == 20  # one stays of each call
        finally:
            await c.call("close_document")
            await c.call("close_document", name="holes.SLDPRT")

    run(tmp_path, body)


def test_callouts_of_holes_with_grooves_and_gaps(tmp_path: Path):
    """A groove inside a blind hole makes SolidWorks write THRU for it, whichever face is given; the sheet has its depth. Texts
    and tolerances on a callout leave the sizes of the hole, which go on following the model."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        await c.call("start_sketch", on="plane:Top")
        await c.call("sketch", entities=[{"type": "rectangle", "corner1": [0, 0], "corner2": [240, 60]}])
        await c.call("finish_sketch")
        await c.call("extrude", depth=30)

        async def cut(x, d=10, **how):
            await c.call("start_sketch", on="face@5,30,-5")
            await c.call("sketch", coords="model", entities=[{"type": "circle", "center": [x, 30, -30], "diameter": d}])
            await c.call("finish_sketch")
            return (await c.call("extrude", cut=True, **how))["feature"]

        await c.call("start_sketch", on="plane:Front")
        await c.call("sketch", entities=[{"type": "rectangle", "corner1": [100, 12], "corner2": [130, 18]}])
        await c.call("finish_sketch")
        await c.call("extrude", cut=True, end="through_all_both")
        for x, how in ((20, {"depth": 20}), (50, {"depth": 20}), (115, {"depth": 25}), (160, {"end": "through_all"})):
            await cut(x, **how)
        depths = [await cut(x, depth=20) for x in (200, 225)]
        for x in (20, 50, 160):
            await cut(x, 11, depth=1.1, start_offset=3)
        for x, y in ((20, 30), (115, 30), (160, 30), (160, 0), (200, 30)):
            await c.call("chamfer", distance=0.7, edges=[f"edge@{x + 5},{y},-30"])
        await c.call("save_document", path="grooves.sldprt")
        try:
            top = (await c.call("create_drawing", sheet="A2", annotations=False, isometric=False, scale="1:1"))["views"][1]["name"]
            await c.call("save_document", path="grooves.slddrw")

            async def called(ref):
                return await c.call("drawing_dimension", view=top, refs=[ref], kind="hole_callout")

            sunk = "\n⌵Ø11.40 X 90°"
            for refs, text, note in ((("edge@25.7,30,-30", "face@25,20,-30", "face@25.5,26.45,-30", "face@20,10,-30"), "Ø10.00↧20.00" + sunk, "The hole is blind, though"),
                                     (("edge@55,30,-30", "face@55,20,-30"), "Ø10.00↧20.00", "The hole is blind, though"),
                                     (("edge@120.7,30,-30", "edge@120,18,-30"), "Ø10.00↧12.00" + sunk, "beyond a gap and ends 25.00"),
                                     (("face@165,20,-30",), "Ø10.00 THRU", None), (("edge@165.7,30,-30",), "Ø10.00 THRU", "does not give the chamfer ⌵Ø11.40"),
                                     (("face@205,20,-30",), "Ø10.00↧20.00" + sunk, None), (("face@230,20,-30",), "Ø10.00↧20.00", None)):
                for ref in refs:
                    out = await called(ref)
                    assert out["text"] == text and (note in out["note"] if note else "note" not in out), (ref, out)
            last = {r["position_mm"][0]: r["name"] for r in (await c.call("view_dimensions", view=top))["dimensions"]}
            sunk_one, plain = (last[x] for x in sorted(last)[-2:])

            async def shown():
                return {r["name"]: r for r in (await c.call("view_dimensions", view=top))["dimensions"]}

            # behind the 1 of a note SolidWorks does not find the 10.00 of the chamfered one again, and its depth stays the old one
            around = {"prefix": "4X ", "suffix": " TYP", "above": "NOTE 1", "below": "BOTH SIDES"}
            await c.call("view_dimensions", view=top, text={sunk_one: around, plain: around})
            texts = await shown()
            assert texts[sunk_one]["text"] == f"NOTE 1\n4X Ø10.00↧20.00 TYP{sunk}\nBOTH SIDES" and texts[plain]["text"] == "NOTE 1\n4X Ø10.00↧20.00 TYP\nBOTH SIDES"
            assert "takes the 1 in front for 10.00" in texts[sunk_one]["warning"] and "warning" not in texts[plain]
            assert "is the chamfer" in await c.fails("view_dimensions", view=top, tolerance={sunk_one: {"type": "fit_with_tolerance", "hole": "H7"}})

            async def deepen(depth):
                await c.call("activate_document", name="grooves.SLDPRT")
                await c.call("set_dimensions", values={f"D1@{f}": depth for f in depths})
                await c.call("activate_document", name="grooves.SLDDRW")
                await c.call("rebuild")

            await deepen(24)
            texts = await shown()
            assert texts[sunk_one]["text"] == f"NOTE 1\n4X Ø10.00↧20.00 TYP{sunk}\nBOTH SIDES" and texts[plain]["text"] == "NOTE 1\n4X Ø10.00↧24.00 TYP\nBOTH SIDES"
            advised = ast.literal_eval(re.search(r"text=(\{.*\}\})", texts[sunk_one]["warning"])[1].replace("<depth now>", "24.00"))
            await c.call("view_dimensions", view=top, text=advised)
            for depth in (24, 22):  # with the present depth it follows again
                await deepen(depth)
                texts = await shown()
                assert texts[sunk_one]["text"] == f"4X Ø10.00↧{depth}.00 TYP{sunk}\nNOTE 1\nBOTH SIDES" and "warning" not in texts[sunk_one], texts
            await c.call("view_dimensions", view=top, text={sunk_one: {"above": "NOTE 1"}})
            released = await c.call("view_dimensions", view=top, text={sunk_one: {"above": ""}})
            assert "is the old one" in next(r for r in released["dimensions"] if r["name"] == sunk_one)["warning"]
            # TYP alone, which SolidWorks would drop with the next change of the depth
            await c.call("view_dimensions", view=top, text={n: {**dict.fromkeys(around, ""), "suffix": " TYP"} for n in (sunk_one, plain)})
            await deepen(24)
            texts = await shown()
            assert texts[sunk_one]["text"] == f"Ø10.00↧24.00 TYP{sunk}" and texts[plain]["text"] == "Ø10.00↧24.00 TYP"
            await c.call("view_dimensions", view=top, text={n: {"suffix": ""} for n in (sunk_one, plain)})
            await deepen(22)
            texts = await shown()
            assert texts[sunk_one]["text"] == "Ø10.00↧22.00" + sunk and texts[plain]["text"] == "Ø10.00↧22.00"
            # a fit goes on the diameter of a hole that was cut, and drawing_check finds the depth in its callout
            fitted = await c.call("view_dimensions", view=top, tolerance={plain: {"type": "fit_with_tolerance", "hole": "H7"}})
            row = next(r for r in fitted["dimensions"] if r["name"] == plain)
            assert row["tolerance"]["plus"] == 0.015 and row["tolerance"]["minus"] == 0 and "0.015" in row["text"] and "↧22.00" in row["text"], row
            by = {r["dimension"].split("@")[1]: r["given_by"] for r in (await c.call("drawing_check"))["by_reference"]}
            assert set(depths) <= set(by)
        finally:
            await c.call("close_document")
            await c.call("close_document", name="grooves.SLDPRT")

    run(tmp_path, body)


def test_callouts_of_stepped_and_relieved_holes(tmp_path: Path):
    """Of a hole that goes on through the floor of a wider one SolidWorks writes the thickness of the part as its depth, and THRU of a
    seat with a ring groove or a relief. On the sheet each has its own depth or THRU, whichever edge or face is given."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        await c.call("start_sketch", on="plane:Top")
        await c.call("sketch", entities=[{"type": "rectangle", "corner1": [0, 0], "corner2": [250, 60]}])
        await c.call("finish_sketch")
        await c.call("extrude", depth=40)
        through, ring, relief = {"end": "through_all"}, {"depth": 1.1, "start_offset": 3}, {"depth": 2, "start_offset": 18}
        for x, *cuts in ((25, (20, {"depth": 20}), (21, ring), (15, through)), (65, (18, {"depth": 8}), (10, through)), (105, (20, {"depth": 20}), (21, relief), (15, through)),
                         (145, (20, {"depth": 10}), (20, {"depth": 10, "start_offset": 30}), (15, through)), (185, (10, {"depth": 20}), (11, relief)), (225, (30, {"depth": 15, "start_offset": 10}), (10, {"depth": 10}))):
            for d, how in cuts:
                await c.call("start_sketch", on="face@2,40,-2")
                await c.call("sketch", coords="model", entities=[{"type": "circle", "center": [x, 40, -30], "diameter": d}])
                await c.call("finish_sketch")
                await c.call("extrude", cut=True, **how)
        for x, r, y in ((25, 10, 40), (65, 9, 40), (105, 10, 40), (145, 10, 40), (145, 10, 0)):
            await c.call("chamfer", distance=0.7, edges=[f"edge@{x + r},{y},-30"])
        await c.call("save_document", path="steps.sldprt")
        try:
            top = (await c.call("create_drawing", sheet="A2", annotations=False, isometric=False, scale="1:1"))["views"][1]["name"]
            made, seat, blind = {}, "\n⌵Ø21.40 X 90°", "The hole is blind, though SolidWorks wrote THRU"
            for refs, text, *notes in ((("edge@35.7,40,-30", "face@35,30,-30", "face@33.7,20,-30"), "Ø20.00↧20.00" + seat, blind, "Behind it is a hole of Ø15.00"), (("face@32.5,10,-30",), "Ø15.00 THRU"),
                                       (("edge@74.7,40,-30", "face@74,35,-30", "face@72,32,-30"), "Ø10.00 THRU\n⌴Ø18.00↧8.00", "wrote the depth 39.30 for Ø10.00; THRU", "depth 7.30 for Ø18.00"),
                                       (("edge@115.7,40,-30", "face@115,30,-30", "face@115.5,21,-30"), "Ø20.00↧20.00" + seat, blind), (("edge@155.7,40,-30", "face@155,35,-30"), "Ø15.00 THRU\nØ20.00↧10.00" + seat),
                                       (("edge@190,40,-30", "face@190,30,-30"), "Ø10.00↧20.00", blind), (("edge@230,40,-30", "face@230,35,-30"), "Ø10.00 THRU", "opens into a wider space that ends 25.00")):
                for ref in refs:
                    out = await c.call("drawing_dimension", view=top, refs=[ref], kind="hole_callout")
                    assert out["text"] == text and all(n in out["note"] for n in notes) and bool(notes) == ("note" in out), (ref, out)
                    made[out["dimension"]] = text
            await c.call("rebuild", force=True)  # with which SolidWorks writes several lines above a chamfer anew
            assert {r["name"]: r["text"] for r in (await c.call("view_dimensions", view=top))["dimensions"]} == made
        finally:
            await c.call("close_document")
            await c.call("close_document", name="steps.SLDPRT")

    run(tmp_path, body)


def test_callouts_ordinates_and_dimension_text(tmp_path: Path):
    """Holes made with a plain cut get a callout with their diameter; ordinate rows hold the distances from the zero; text
    goes around a value, which stays."""

    async def body(c: Session):
        await drilled_plate(c, "plate.sldprt")
        await c.call("hole", kind="tapped", size="M5", depth=12, positions=[[50, 20, -30]])
        await c.call("save_document", path="plate.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A2", annotations=False, isometric=False, scale="1:1")
            front, top = d["views"][0]["name"], d["views"][1]["name"]
            rim = "edge@16,20,-12"
            call = await c.call("drawing_dimension", view=top, refs=[rim], kind="hole_callout")
            assert call["text"] == "Ø8.00 THRU"
            tapped = await c.call("drawing_dimension", view=top, refs=["edge@52.1,20,-30"], kind="hole_callout")
            assert "M5" in tapped["text"] and "12.00" in tapped["text"], tapped

            async def shown():
                return {r["name"]: r["text"] for r in (await c.call("view_dimensions", view=top))["dimensions"]}

            before = await shown()
            assert before == {call["dimension"]: call["text"], tapped["dimension"]: tapped["text"]}
            assert "end-on" in await c.fails("drawing_dimension", view=front, refs=[rim], kind="hole_callout")
            assert "not a hole" in await c.fails("drawing_dimension", view=top, refs=["edge@50,20,0"], kind="hole_callout")
            assert "several holes" in await c.fails("drawing_dimension", view=top, refs=["face@50,20,-10"], kind="hole_callout")

            holes = ["edge@16,20,-12", "edge@92,20,-12", "edge@16,20,-48"]
            across = await c.call("drawing_dimension", view=top, refs=["vertex@0,20,0", *holes, "edge@100,20,-30"], kind="ordinate", orientation="horizontal")
            assert [r["value"] for r in across["dimensions"]] == pytest.approx([0, 12, 88, 100]) and across["in_line_with_another"] == holes[2:]
            up = await c.call("drawing_dimension", view=top, refs=["edge@50,20,0", *holes], kind="ordinate", orientation="vertical")
            assert [r["value"] for r in up["dimensions"]] == pytest.approx([0, 12, 48])
            top_edge, side = d["views"][1]["outline_mm"][3], d["views"][1]["outline_mm"][0]
            assert all(r["position_mm"][1] > top_edge for r in across["dimensions"]) and all(r["position_mm"][0] < side for r in up["dimensions"])
            level = across["dimensions"][0]["position_mm"][1]
            overall = await c.call("drawing_dimension", view=top, refs=["vertex@0,20,0", "vertex@100,20,0"], orientation="horizontal")
            assert overall["position_mm"][1] > level + 15  # above the upright texts of the row
            before = await shown()
            assert len(before) == 2 + 4 + 3 + 1
            assert "horizontal" in await c.fails("drawing_dimension", view=top, refs=["vertex@0,20,0", rim], kind="ordinate")
            assert "square" in await c.fails("drawing_dimension", view=top, refs=["vertex@0,20,0", "edge@50,20,0"], kind="ordinate", orientation="horizontal")
            assert "in line" in await c.fails("drawing_dimension", view=top, refs=[rim, "edge@92,20,-12"], kind="ordinate", orientation="vertical")

            across_all = await c.call("drawing_dimension", view=front, refs=["vertex@0,0,0", "vertex@100,0,0"], orientation="horizontal")
            over = (await c.call("view_dimensions", view=front, text={across_all["dimension"]: {"prefix": "OVER "}}))["dimensions"][0]
            assert over["text"] == "OVER 100.00"  # and its R is no radius
            text = {across_all["dimension"]: {"prefix": "2X ", "suffix": " TYP", "above": "SEE NOTE 1", "below": "BOTH SIDES"}}
            row = (await c.call("view_dimensions", view=front, text=text))["dimensions"][0]
            assert row["value"] == pytest.approx(100) and row["text"].split("\n") == ["SEE NOTE 1", "2X 100.00 TYP", "BOTH SIDES"]
            await c.fails("view_dimensions", view=top, text={call["dimension"]: {"prefix": "4X "}, tapped["dimension"]: {"prefix": "2X "}})
            assert await shown() == before  # the wizard's own callout has no room for it, and neither was changed
            for prefix in ("OUTER ", "4X "):  # the last letter of a word is no radius either
                await c.call("view_dimensions", view=top, text={call["dimension"]: {"prefix": prefix}})
                assert await shown() == {**before, call["dimension"]: f"{prefix}Ø8.00 THRU"}
            fewer = {r["name"]: r for r in (await c.call("view_dimensions", view=top, decimals={call["dimension"]: 1, tapped["dimension"]: 1}))["dimensions"]}
            assert fewer[call["dimension"]]["text"] == "4X Ø8.0 THRU" and "4.2 " in fewer[tapped["dimension"]]["text"], fewer
            places = {r["name"]: r["position_mm"] for r in (await c.call("view_dimensions", view=top, arrange=True))["dimensions"]}
            assert all(places[r["dimension"]] == r["position_mm"] for r in across["dimensions"] + up["dimensions"])
            assert places[overall["dimension"]][1] > level + 15
            name = across_all["dimension"]  # everything in one call, the place last
            row = (await c.call("view_dimensions", view=front, arrange=True, move={name: [120, 100]}, decimals={name: 1}, text={name: {"above": "", "below": ""}},
                                tolerance={name: {"plus": 0.2, "minus": 0.1}}))["dimensions"][0]
            assert row["position_mm"] == pytest.approx([120, 100], abs=0.01) and row["decimals"] == 1 and "SEE" not in row["text"]
            assert row["tolerance"] == {"type": "bilateral", "plus": 0.2, "minus": 0.1}
        finally:
            await c.call("close_document")
            await c.call("close_document", name="plate.SLDPRT")

    run(tmp_path, body)


def test_holes_called_out_and_marked(tmp_path: Path):
    """A hole is called out with its depth whichever end or face of it is named, and a boss not at all; a face that cannot have
    a centreline in a view is named; annotations that do not fit a view stay in theirs, and the view goes."""

    async def body(c: Session):
        async def circle(on: str, at: list[float], diameter: float, **extrude):
            await c.call("start_sketch", on=on)
            await c.call("sketch", coords="model", entities=[{"type": "circle", "center": at, "diameter": diameter}])
            await c.call("finish_sketch")
            await c.call("extrude", **extrude)

        await block(c, 100, 60, 20)
        await circle("face@50,20,-5", [30, 20, -30], 30, depth=10)
        await circle("face@42,30,-30", [30, 30, -30], 10, cut=True, end="through_all")
        await circle("face@50,20,-5", [80, 20, -30], 6, cut=True, depth=10)
        await circle("face@100,10,-30", [100, 10, -50], 8, cut=True, depth=20)
        await circle("face@50,20,-5", [60, 20, -50], 12, cut=True, end="through_all_both")
        await c.call("add_datum", face="face@50,20,-5", label="A")
        await c.call("add_datum", face="face@0,10,-30", label="B")
        views = (await c.call("annotation_views"))["views"]
        names = [n["name"] for v in views for n in v["annotations"]]
        assert "must face that direction" in await c.fails("annotation_views", action="create", direction="top", annotations=names)
        assert (await c.call("annotation_views"))["views"] == views
        await c.call("save_document", path="boss.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A2", annotations=False, isometric=False, scale="1:1")
            top, right = d["views"][1]["name"], d["views"][2]["name"]
            for ref in ("face@83,15,-30", "edge@83,20,-30", "edge@83,10,-30", "face@80,10,-30"):  # its wall, its rim, the edge around its floor, the floor
                assert (await c.call("drawing_dimension", view=top, refs=[ref], kind="hole_callout"))["text"] == "Ø6.00↧10.00", ref
            for ref in ("face@42,30,-30", "edge@35,30,-30", "face@35,15,-30", "edge@35,0,-30"):  # SolidWorks calls it 30 deep from below
                assert (await c.call("drawing_dimension", view=top, refs=[ref], kind="hole_callout"))["text"] == "Ø10.00 THRU", ref
            for ref in ("edge@66,20,-50", "face@66,10,-50", "edge@66,0,-50"):  # the rim where the cut starts is no circle to SolidWorks
                assert (await c.call("drawing_dimension", view=top, refs=[ref], kind="hole_callout"))["text"] == "Ø12.00 THRU", ref
            assert solidworks(lambda SW: sum(bool(SW.cast(d, "IDisplayDimension").IsHoleCallout()) for d in drawing_view(SW, top).GetDisplayDimensions() or [])) == 11
            assert (await c.call("drawing_dimension", view=right, refs=["face@90,14,-50"], kind="hole_callout"))["text"] == "Ø8.00↧20.00"
            for ref in ("edge@45,30,-30", "face@45,25,-30"):
                assert "not a hole" in await c.fails("drawing_dimension", view=top, refs=[ref], kind="hole_callout")

            along, across = "face@90,14,-50", "face@83,15,-30"
            assert "end-on" in await c.fails("edit_view", view=right, centerlines=[along])
            for refs, added, without in (([along, across], 1, [along]), ([along], 0, [along]), ([across], 0, None)):
                lines = await c.call("edit_view", view=right, centerlines=refs)
                assert lines["centerlines"] == {"added": added, "total": 1, **({"without": without} if without else {})}, lines
                assert (along in lines["note"]) if without else ("have one already" in lines["note"])
            both = (await c.call("edit_view", view=right, scale="1:2", centerlines=[across]))["note"]
            assert "have one already" in both and "text size" in both
        finally:
            await c.call("close_document")
            await c.call("close_document", name="boss.SLDPRT")

    run(tmp_path, body)


def test_revisions_added_and_breaks_checked(tmp_path: Path):
    """Revisions go to the block that is there, with their letters and symbols, or not at all; a view that is broken says
    so; a break-out counts the faces cut."""

    async def body(c: Session):
        await block(c, 400, 30, 30)
        await c.call("start_sketch", on="face@0,15,-15")
        await c.call("sketch", coords="model", entities=[{"type": "circle", "center": [0, 15, -15], "diameter": 16}])
        await c.call("finish_sketch")
        await c.call("extrude", cut=True, end="through_all")
        await c.call("save_document", path="bar.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A2", sheet_format="iso", annotations=False, isometric=False, scale="1:2")
            front, top = d["views"][0]["name"], d["views"][1]["name"]

            def symbols(SW):
                return sorted(t for t, owner in note_list(SW) if t in ("A", "B", "C", "D") and owner == 1)  # the border has its zone letters

            made = await c.call("drawing_table", kind="revision", revisions=[{"rev": "A", "description": "INITIAL RELEASE"}])
            assert made["revision_table"] == "created"
            more = await c.call("drawing_table", kind="revision", revisions=[
                {"rev": "B", "description": "BORE WAS 14", "approved": "QA", "symbols": [[60, 380], [80, 380]]}, {"rev": "C", "approved": None, "date": None, "symbols": [[100, 380]]}])
            assert more["revision_table"] == "added" and more["symbols"] == 3
            assert [r[1:3] for r in more["rows"][-3:]] == [["A", "INITIAL RELEASE"], ["B", "BORE WAS 14"], ["C", ""]]
            assert [r[4] for r in more["rows"][-2:]] == ["QA", ""] and all(r[3] for r in more["rows"][-3:])  # the dates fill in
            assert more["box_mm"][3] - more["box_mm"][1] > made["box_mm"][3] - made["box_mm"][1]
            assert solidworks(symbols) == ["B", "B", "C"]
            for rows in ([{"rev": "D"}, {"rev": "b"}], [{"rev": "D"}, {"rev": "D"}]):
                await c.fails("drawing_table", kind="revision", revisions=rows)
            assert "position" in await c.fails("drawing_table", kind="revision", revisions=[{"rev": "D"}], position=[500, 400])
            again = await c.call("drawing_table", kind="revision", revisions=[{"rev": "D"}])
            assert again["rows"][:-1] == more["rows"] and again["rows"][-1][1] == "D"  # nothing of the refused ones

            # the bore (y 7 to 23) lies along the bar; the cut face is what is left of it above and below the bore
            cut = await c.call("breakout_section", view=front, center=[200, 15, 0], radius=12, depth=15)
            assert cut["cut_faces"] == 2
            assert (await c.call("breakout_section", view=top, center=[200, 30, -15], radius=3, depth=10))["cut_faces"] == 0  # open into the bore

            whole = d["views"][1]["outline_mm"]
            first = (await c.call("broken_view", view=top, start=[40, 30, -15], end=[140, 30, -15]))["outline_mm"]
            second = (await c.call("broken_view", view=top, start=[260, 30, -15], end=[360, 30, -15]))["outline_mm"]
            lengths = [o[2] - o[0] for o in (whole, first, second)]
            assert 30 < lengths[0] - lengths[1] < 50 and 30 < lengths[1] - lengths[2] < 50, lengths  # 100 mm at 1:2, less the gap
            assert (await c.call("drawing_views"))["views"][1]["broken"] is True
            assert "overlaps a break" in await c.fails("broken_view", view=top, start=[60, 30, -15], end=[200, 30, -15])  # SolidWorks adds none
            # places in a broken view are those of the whole part, also near an end that is drawn further in: the bore is 7 mm down
            assert (await c.call("breakout_section", view=top, center=[390, 30, -15], radius=6, depth=5))["cut_faces"] == 1
            end = await c.call("detail_view", view=top, center=[398, 30, -15], radius=8)
            assert "no edge" not in end.get("warning", ""), end
        finally:
            await c.call("close_document")
            await c.call("close_document", name="bar.SLDPRT")

    run(tmp_path, body)


def test_assembly_sections_explosions_and_parts_lists(tmp_path: Path):
    """Shafts and pins stay whole in a section; a drawing shows the configuration asked for and the assembly exploded;
    a parts list counts the parts, the assembly's own components, or both levels."""

    async def body(c: Session):
        async def rod(name: str, diameter: float, length: float, **properties):
            await c.call("new_document", kind="part")
            await c.call("start_sketch", on="plane:Top")
            await c.call("sketch", entities=[{"type": "circle", "center": [0, 0], "diameter": diameter}])
            await c.call("finish_sketch")
            await c.call("extrude", depth=length)
            if properties:
                await c.call("custom_properties", set=properties)
            await c.call("save_document", path=name)

        await rod("shaft.sldprt", 10, 50)
        await rod("pin.sldprt", 6, 40, IsFastener="1")
        await block(c, 80, 40, 30, -40, -20)
        await c.call("start_sketch", on="plane:Top")
        await c.call("sketch", entities=[{"type": "circle", "center": [x, 0], "diameter": dia} for x, dia in ((-25, 6), (0, 10), (25, 6))])
        await c.call("finish_sketch")
        await c.call("extrude", cut=True, end="through_all")
        await c.call("save_document", path="block.sldprt")
        await c.call("new_document", kind="assembly")
        await c.call("insert_component", path="block.sldprt", fix=True)
        await c.call("insert_component", path="pin.sldprt", position=[25, 0, 0])
        await c.call("save_document", path="sub.sldasm")
        await c.call("new_document", kind="assembly")
        await c.call("insert_component", path="sub.sldasm", fix=True)
        await c.call("insert_component", path="shaft.sldprt", position=[0, -5, 0])
        await c.call("insert_component", path="pin.sldprt", position=[-25, 0, 0])
        await c.call("exploded_view", steps=[{"components": ["shaft-1"], "direction": "y", "distance": 100}], show=False)
        await c.call("configurations", action="add", name="Bare")
        await c.call("feature_action", features=["shaft-1"], action="suppress", configurations=["Bare"])
        await c.call("configurations", action="activate", name="Default")
        await c.call("save_document", path="top.sldasm")
        try:
            d = await c.call("create_drawing", sheet="A1", annotations=False, scale="1:1", configuration="bare")
            front, top, right, iso = [v["name"] for v in d["views"]]
            assert d["configuration"] == "Bare" and {v["configuration"] for v in (await c.call("drawing_views"))["views"]} == {"Bare"}
            cut = {"view": top, "direction": "horizontal"}
            assert (await c.call("section_view", **cut))["cut_faces"] == 4 + 2  # the block in four pieces and both pins, without the shaft
            assert "suppressed" in await c.fails("section_view", **cut, exclude=["shaft-1"])
            assert "exploded_view" in await c.fails("edit_view", view=iso, exploded=True)  # this configuration has none

            assert (await c.call("edit_view", view=front, configuration="Default"))["configuration"] == "Default"
            full = await c.call("section_view", **cut)
            assert full["cut_faces"] == 4 + 3
            some = await c.call("section_view", **cut, exclude=["shaft-1", "sub-1/pin-1"])
            assert some["cut_faces"] == 5 and some["cut_faces_left_out"] == 2 and sorted(some["excluded"]) == ["shaft-1", "sub-1/pin-1"]
            rest = await c.call("section_view", **cut, exclude=["sub-1", "shaft-1"])
            assert rest["cut_faces"] == 1 and rest["cut_faces_left_out"] == 6  # the pin beside the sub-assembly
            pins = await c.call("section_view", **cut, exclude_fasteners=True)
            assert pins["cut_faces"] == 5 and pins["cut_faces_left_out"] == 2 and pins["fasteners_excluded"] is True
            behind = [await c.call("section_view", **cut, offset=-8, flip=True, **more) for more in ({}, {"depth": 2})]
            tall, low = [v["outline_mm"][3] - v["outline_mm"][1] for v in behind]
            assert tall - low == pytest.approx(20, abs=0.2) and behind[1]["depth"] == 2  # the shaft (-5 to 45) is 3 mm behind this cut, the block 0 to 30
            opened = await c.call("breakout_section", view=front, center=[0, 15, 20], radius=8, depth=20)
            assert opened["cut_faces"] == 3 and "warning" not in opened  # the block left and right of the shaft, and the shaft
            before = (await c.call("drawing_views"))["views"]
            assert "nut-1" in await c.fails("section_view", **cut, exclude=["nut-1"])
            assert (await c.call("drawing_views"))["views"] == before

            tall = await c.call("add_view", orientation="front", exploded=True, scale="1:2")
            assert tall["exploded"] is True and tall["configuration"] == "Default"
            low = await c.call("edit_view", view=tall["view"], exploded=False)
            heights = [v["outline_mm"][3] - v["outline_mm"][1] for v in (tall, low)]
            # shown from -5 to 145 mm instead of from -5 to 45, at 1:2
            assert heights[0] - heights[1] == pytest.approx(50, abs=0.2) and "exploded" not in low

            def names(table, columns):
                return [[str(r[c]).strip() for c in columns] for r in table["rows"][1:]]

            parts = await c.call("drawing_table", kind="bom", view=front, balloons=False)
            assert sorted(names(parts, (1, 3))) == [["block", "1"], ["pin", "2"], ["shaft", "1"]]
            own = await c.call("drawing_table", kind="bom", view=front, balloons=False, bom_type="top_level")
            assert sorted(names(own, (1, 3))) == [["pin", "1"], ["shaft", "1"], ["sub", "1"]]
            both = await c.call("drawing_table", kind="bom", view=front, balloons=False, bom_type="indented")
            assert names(both, (0, 1, 3)) == [["1", "sub", "1"], ["1.1", "block", "1"], ["1.2", "pin", "1"], ["2", "shaft", "1"], ["3", "pin", "1"]]
        finally:
            for name in (None, "top.SLDASM", "sub.SLDASM", "block.SLDPRT", "pin.SLDPRT", "shaft.SLDPRT"):
                try:
                    await c.call("close_document", **({"name": name} if name else {}))
                except AssertionError:
                    pass

    run(tmp_path, body)
