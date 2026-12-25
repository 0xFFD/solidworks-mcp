"""The drawing check and what stands round the views, against a real SolidWorks: read back from the sheet and compared with numbers."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()


def solidworks(read):
    """read(SW) in this process, for facts about the drawing that no tool reports."""
    from solidworks_mcp.com import SW, on_com

    return on_com(lambda: read(SW))


def sheet_view(SW, name: str):
    from solidworks_mcp import tools_drawing as td

    return td._view(SW.drawing(SW.active("drawing")), name)


def leader_ends(SW, view: str) -> list[tuple[float, float]]:
    """How far to the right of the part's left edge in a view, and above its lowest one, each leader there ends, in sheet mm."""
    from solidworks_mcp.tools_check import drawn_box

    v = sheet_view(SW, view)
    left, low, *_ = drawn_box(v)
    leaders = [list(a.GetLeaderPointsAtIndex(0)) for a in SW.cast_all(v.GetAnnotations() or [], "IAnnotation") if a.GetLeaderCount()]
    return sorted(((p[-3] - left) * 1000, (p[-2] - low) * 1000) for p in leaders)  # from the text to the feature


async def plate(c: Session, w: float, d: float, h: float):
    """A plate centred on the origin of the Top plane, its length and width dimensioned."""
    await c.call("new_document", kind="part")
    await c.call("start_sketch", on="plane:Top")
    await c.call("sketch", entities=[{"type": "rectangle", "corner1": [-w / 2, -d / 2], "corner2": [w / 2, d / 2]}])
    await c.call("modify_sketch", operations=[{"op": "dimension", "items": ["seg:0"], "value": w}, {"op": "dimension", "items": ["seg:1"], "value": d}])
    await c.call("finish_sketch")
    await c.call("extrude", depth=h)


async def holes(c: Session, top: float, *circles: tuple[float, float, float]):
    await c.call("start_sketch", on=f"face@0,{top},0")
    await c.call("sketch", entities=[{"type": "circle", "center": [x, y], "radius": r} for x, y, r in circles])
    await c.call("finish_sketch", fully_define=True)
    return (await c.call("extrude", cut=True, end="through_all"))["feature"]


def drawn_in(SW, view: str) -> list[tuple[int, bool]]:
    """Kind (swSketchSegments_e) and whether it is construction of every segment in a view's own sketch."""
    from solidworks_mcp.tools_drawing import _drawn_in

    return [(s.GetType(), bool(s.ConstructionGeometry)) for s in _drawn_in(sheet_view(SW, view))]


def drawn(SW, view: str) -> list[float]:
    """The box round the lines of the model shown in a view, sheet mm."""
    from solidworks_mcp.tools_check import drawn_box

    return [1000 * c for c in drawn_box(sheet_view(SW, view))]


def size(box) -> tuple[float, float]:
    return box[2] - box[0], box[3] - box[1]


def format_text(SW) -> tuple[str, list[float]]:
    """A text of the sheet format in the title block, and its upper left corner in sheet mm."""
    from solidworks_mcp import tools_check as tc

    s = tc._Sheet(SW.drawing(SW.active("drawing")))
    w, h = 420, 297
    box, item = next((b, i) for i in s.printed if (b := [c * 1000 for c in i.text()]) and w / 2 < b[0] < w - 40 and 25 < b[1] < h / 3)
    return item.name, [box[0], box[3]]


def named(created: dict, side: str) -> str:
    return next(v["name"] for v in created["views"] if side in (v["orientation"] or ""))


def kinds(check: dict) -> list[str]:
    return sorted(p["kind"] for p in check["problems"])


def test_drawing_check(tmp_path: Path):
    """A drawing made here is clean but for its empty title block; then every fault put on it is found, once and where it is."""

    async def body(c: Session):
        await plate(c, 120, 80, 12)
        cut = await holes(c, 12, (-40, 20, 4), (30, -15, 6))
        await c.call("save_document", path="check.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", sheet_format="iso", scale="1:1", isometric=False)
            top = named(d, "Top")
            await c.call("view_dimensions", view=top, arrange=True)
            await c.call("save_document", path="check.slddrw")
            r = await c.call("drawing_check")
            assert not r["ok"] and kinds(r) == ["empty_title_field"] and not r["not_checked"], r
            assert "Description" in r["problems"][0]["what"]
            assert solidworks(lambda SW: SW.active("drawing").GetSaveFlag()) is False  # looking changes nothing
            await c.call("add_note", text="FIRST", position=[60, 40])
            await c.call("add_note", text="SECOND", position=[62, 41])
            await c.call("add_note", text="OFF THE SHEET", position=[-5, 20])
            r = await c.call("drawing_check")
            found = {p["kind"]: p for p in r["problems"]}
            assert kinds(r) == ["empty_title_field", "outside_area", "text_overlap"], r
            assert "FIRST" in found["text_overlap"]["what"] and "SECOND" in found["text_overlap"]["what"]
            assert math.dist(found["text_overlap"]["at"], [68, 38]) < 12
            field, corner = solidworks(format_text)
            await c.call("add_note", text="ON THE TITLE BLOCK", position=corner)
            r = await c.call("drawing_check")
            assert any(field in p["what"] and "ON THE TITLE BLOCK" in p["what"] for p in r["problems"]), (field, r)
            await c.call("activate_document", name="check.sldprt")
            await c.call("feature_action", action="suppress", features=[cut])
            await c.call("activate_document", name="check.slddrw")
            await c.call("rebuild")
            r = await c.call("drawing_check")
            assert "dangling" in kinds(r), r
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_drawing_check_is_content_with_its_fixes(tmp_path: Path):
    """A view at another scale and model dimensions that are missing: once done as the check says, they are not reported again."""

    async def body(c: Session):
        await plate(c, 120, 80, 12)
        await c.call("save_document", path="fixes.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", sheet_format="iso", scale="1:1", isometric=False, annotations=False)
            top = named(d, "Top")
            iso = await c.call("add_view", orientation="isometric", scale="1:2")
            r = await c.call("drawing_check")
            assert {"scale_not_shown", "missing_dimension"} <= set(kinds(r)) and "by_reference" not in r, r
            count = int(next(p["what"] for p in r["problems"] if p["kind"] == "missing_dimension").split()[0])
            x0, y0, *_ = iso["outline_mm"]
            await c.call("add_note", text="SCALE 1:2", position=[x0 + 5, y0 - 3])
            await c.call("drawing_dimension", view=top, refs=["edge@0,12,40"])  # the length of 120
            r = await c.call("drawing_check")
            assert "scale_not_shown" not in kinds(r), r
            assert len(r["by_reference"]) == 1 and r["by_reference"][0]["view"] == top, r
            left = next(p["what"] for p in r["problems"] if p["kind"] == "missing_dimension")
            assert int(left.split()[0]) == count - 1 and r["by_reference"][0]["dimension"] not in left
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_dimensions_of_the_configuration_drawn(tmp_path: Path):
    """A drawing of the configuration with the hole wants its diameter, one of the blank does not, whichever is active in the part."""

    async def body(c: Session):
        await plate(c, 120, 80, 12)
        cut = await holes(c, 12, (-40, 20, 4))
        await c.call("configurations", action="add", name="Blank")
        await c.call("feature_action", features=[cut], action="suppress", configurations=["Blank"])
        await c.call("save_document", path="variants.sldprt")
        whole = next(x["name"] for x in (await c.call("configurations"))["configurations"] if x["name"] != "Blank")
        missing, unread = {}, {}
        for active in (whole, "Blank"):
            for drawn in (whole, "Blank"):
                await c.call("activate_document", name="variants.sldprt")
                await c.call("configurations", action="activate", name=active)
                await c.call("create_drawing", sheet="A3", scale="1:1", isometric=False, annotations=False, configuration=drawn)
                r = await c.call("drawing_check")
                await c.call("close_document", save=False)
                what = next(p["what"] for p in r["problems"] if p["kind"] == "missing_dimension")
                missing[active, drawn], unread[active, drawn] = int(what.split()[0]), r["not_checked"]
        print("missing by (active, drawn):", missing, unread)
        assert missing[whole, "Blank"] == missing["Blank", "Blank"] < missing[whole, whole]
        # when SolidWorks hides the dimensions of a feature that is suppressed in the active configuration, that is said
        assert missing["Blank", whole] == missing[whole, whole] or cut in unread["Blank", whole][0]

    run(tmp_path, body)


def test_symbol_without_text_or_lines(tmp_path: Path):
    """A dowel symbol, drawn as a circle with two dark quarters, does not keep the check from finding two notes on each other."""

    async def body(c: Session):
        await plate(c, 120, 80, 12)
        await holes(c, 12, (-40, 20, 4))
        await c.call("save_document", path="dowel.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", scale="1:1", isometric=False)
            top = named(d, "Top")

            def dowel(SW):
                from solidworks_mcp import tools_drawing as td

                doc = SW.active("drawing")
                drw = SW.drawing(doc)
                with td._pointed_at(doc, drw, td._view(drw, top), "edge@-36,12,-20"):
                    made = drw.InsertDowelSymbol()
                assert made is not None
                found = [a for a in SW.cast_all(td._view(drw, top).GetAnnotations() or [], "IAnnotation") if a.GetType() == SW.C.swDowelSym]
                data = [SW.cast(a.GetDisplayData(), "IDisplayData") for a in found]
                return [(x.GetTextCount(), x.GetLineCount(), x.GetArcCount(), x.GetPolygonCount()) if x is not None else None for x in data]

            print("dowel symbol: texts, lines, arcs, polygons", drawn := solidworks(dowel))
            assert len(drawn) == 1
            await c.call("add_note", text="FIRST", position=[60, 40])
            await c.call("add_note", text="SECOND", position=[62, 41])
            r = await c.call("drawing_check")
            assert "text_overlap" in kinds(r) and not r["not_checked"], r
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_labels_in_columns(tmp_path: Path):
    """Diameters and frames stand beside the view in the order of their holes, without crossings, and stay when arranged again."""

    async def body(c: Session):
        await plate(c, 120, 80, 20)
        circles = [(-45, -25, 3), (-45, 10, 4), (-20, 30, 5), (10, -10, 9), (40, 25, 6), (45, -30, 3.5), (30, -5, 2.5)]
        await holes(c, 20, *circles)
        await c.call("add_datum", face="face@55,0,0", label="A")
        await c.call("add_geometric_tolerance", face="face@19,10,10", characteristic="position", tolerance=0.1, datums=["A"], diameter_zone=True)
        await c.call("save_document", path="columns.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", scale="1:1", isometric=False)
            top = named(d, "Top")
            r = await c.call("view_dimensions", view=top, arrange=True)
            rows = {n["name"] for n in r["dimensions"] if "Ø" not in n["text"]}  # with one on either side of the view a leader has to cross it
            assert not [pair for pair in r["annotations"]["crossings"] if not rows & set(pair)] and r["annotations"]["clear"], r["annotations"]
            x0, y0, x1, y1 = r["outline_mm"]
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2  # the plate is centred on the origin, and so is its view
            sides: dict[bool, list[tuple[float, float]]] = {}
            for _, y, radius in circles:
                row = next(n for n in r["dimensions"] if n["unit"] == "mm" and abs(n["value"] - 2 * radius) < 1e-6 and "Ø" in n["text"])
                px, py = row["position_mm"]
                assert not (x0 < px < x1 and y0 < py < y1), row  # beside the view, not on it
                sides.setdefault(px > cx, []).append((cy + y, py))
            for side in sides.values():
                heights = [text for _, text in sorted(side)]
                assert heights == sorted(heights), sides
            again = await c.call("view_dimensions", view=top, arrange=True)
            assert again["annotations"]["moved"] == 0
            assert all(math.dist(p["position_mm"], q["position_mm"]) < 0.3 for p, q in zip(r["dimensions"], again["dimensions"]))
            hand = next(n["name"] for n in again["dimensions"] if n["value"] == 10 and "Ø" in n["text"])  # the highest hole
            await c.call("view_dimensions", view=top, move={hand: [x1 + 70, y1 - 5]})  # by hand: over the rows of dimensions, where nothing is
            for side in (top, named(d, "Front")):
                r = await c.call("view_dimensions", view=side, arrange=True)
                at = next(n["position_mm"] for n in (await c.call("view_dimensions", view=top))["dimensions"] if n["name"] == hand)
                assert math.dist(at, [x1 + 70, y1 - 5]) < 0.3, r["annotations"]
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_notes_with_leaders(tmp_path: Path):
    """Notes and flags point at the places asked for, on an edge and within a face, and stand clear; a flag without its general
    note is told."""

    async def body(c: Session):
        await plate(c, 100, 60, 20)
        await c.call("save_document", path="notes.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", scale="1:1", isometric=False)
            front = named(d, "Front")
            await c.call("add_note", text="NOTES:\n1. BREAK EDGES 0.2-0.5\n2. MASK BEFORE ANODIZE", position=[30, 60])
            n = await c.call("add_note", text="MASK DURING ANODIZE", view=front, attach="edge@0,20,30")
            assert n["attached_to"]
            f = await c.call("add_note", flag=2, view=front, attach="edge@50,10,30")
            assert "warning" not in f
            assert "warning" in await c.call("add_note", flag=9, view=front, attach="edge@-50,10,30")
            s = await c.call("add_note", text="BOND THIS SURFACE", view=front, attach="face@20,8,30")
            ends = solidworks(lambda SW: leader_ends(SW, front))
            assert [c for p in ends for c in p] == pytest.approx([0, 10, 50, 20, 70, 8, 100, 10], abs=0.5), ends
            assert n["box_mm"][3] - n["box_mm"][1] < 6 and s["box_mm"][3] - s["box_mm"][1] < 6  # one line of text, without the leader
            r = await c.call("drawing_check")
            assert not [p for p in r["problems"] if "note" in p["what"]], r
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_weld_symbols(tmp_path: Path):
    """An ISO fillet weld all round on the edge asked for, with its length and process; a bare size is refused."""

    async def body(c: Session):
        await plate(c, 100, 60, 20)
        await c.call("document_settings", drafting_standard="iso")
        await c.call("save_document", path="weld.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", scale="1:1", isometric=False)
            front = named(d, "Front")
            assert "z5" in await c.fails("add_weld_symbol", view=front, edge="edge@0,20,30", size="5")
            w = await c.call("add_weld_symbol", view=front, edge="edge@0,20,30", size="z5", length="3x50(100)", all_around=True, process="141")
            assert w["standard"] == "ISO" and w["arrow_side"] == "z5 fillet 3x50(100)" and "other_side" not in w, w
            assert solidworks(lambda SW: leader_ends(SW, front))[0] == pytest.approx((50, 20), abs=0.5)
            texts, _ = solidworks(lambda SW: symbol_data(SW, front, w["weld_symbol"]))
            assert sorted(texts) == ["141", "3x50(100)", "<WELD-FILL>", "z5"], texts
            w = await c.call("add_weld_symbol", view=front, edge="edge@0,20,30", size="z5", length="3x50(100)", side="both", other={"size": "z3"})
            assert (w["arrow_side"], w["other_side"]) == ("z5 fillet 3x50(100)", "z3 fillet 3x50(100)"), w
            x0, y0, x1, y1 = next(v["outline_mm"] for v in d["views"] if v["name"] == front)
            w = await c.call("add_weld_symbol", view=front, edge="edge@0,20,30", weld="v")  # without a text at all
            assert solidworks(lambda SW: symbol_data(SW, front, w["weld_symbol"]))[0] == ["<WELD-BUSV>"]
            x, y = w["position_mm"]
            assert w["arrow_side"] == "v" and "warning" not in w and not (x0 < x < x1 and y0 < y < y1), w
            r = await c.call("drawing_check")
            # the height of the plate stands on their side of the view, and their leaders have to cross it
            assert not [p for p in r["problems"] if "weld" in p["what"] and (p["kind"] != "leader_crossing" or "D1@Boss-Extrude1" not in p["what"])], r
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def symbol_data(SW, view: str, name: str) -> tuple[list[str], int]:
    """Texts and number of lines that a symbol in a view draws."""
    a = next(a for a in SW.cast_all(sheet_view(SW, view).GetAnnotations() or [], "IAnnotation") if a.GetName() == name)
    data = SW.cast(a.GetDisplayData(), "IDisplayData")
    return [data.GetTextAtIndex(i) for i in range(data.GetTextCount())], data.GetLineCount()


@pytest.mark.parametrize("overall, own", [("asme", None), ("iso", "ANSI"), ("asme", "ISO")])
def test_weld_symbols_follow_their_own_standard(tmp_path: Path, overall: str, own: str | None):
    """The arrow side stands below the line in ASME and above it in ISO, by the base standard of the weld symbols, not by the overall one."""

    async def body(c: Session):
        await plate(c, 100, 60, 20)
        await c.call("document_settings", drafting_standard=overall)
        await c.call("save_document", path="own.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", scale="1:1", isometric=False)
            front = named(d, "Front")

            def standards(SW) -> list[int]:
                C, ext = SW.C, SW.cast(SW.active("drawing").Extension, "IModelDocExtension")
                if own:
                    assert ext.SetUserPreferenceInteger(C.swDetailingDimensionStandard, C.swDetailingWeldSymbol, getattr(C, f"swDetailingStandard{own}"))
                return [ext.GetUserPreferenceInteger(C.swDetailingDimensionStandard, o) for o in (C.swDetailingNoOptionSpecified, C.swDetailingWeldSymbol)]

            print(overall, own, "overall and weld symbol standard (1 ANSI, 2 ISO, 8 user defined):", solidworks(standards))
            iso = (own or overall).upper() == "ISO"
            size, wrong = ("z5", "6") if iso else ("6", "z5")
            error = await c.fails("add_weld_symbol", view=front, edge="edge@0,20,30", size=wrong)
            assert ("'z6'" if iso else "'5'") in error, error

            def texts(SW, name: str) -> list[str]:
                a = next(a for a in SW.cast_all(sheet_view(SW, front).GetAnnotations() or [], "IAnnotation") if a.GetName() == name)
                ws, data = SW.cast(a.GetSpecificAnnotation(), "IWeldSymbol"), SW.cast(a.GetDisplayData(), "IDisplayData")
                assert ("<WELD-FILL>" if iso else "<AWLD-FILL>") in [data.GetTextAtIndex(i) for i in range(data.GetTextCount())]
                return [ws.GetText(SW.C.swWeldLeftTextAbove) or "", ws.GetText(SW.C.swWeldLeftTextBelow) or ""]

            for side, above in (("arrow", iso), ("other", not iso)):
                w = await c.call("add_weld_symbol", view=front, edge="edge@0,20,30", size=size, side=side)
                assert w["standard"] == ("ISO" if iso else "ASME") and w[f"{side}_side"] == f"{size} fillet", w
                assert solidworks(lambda SW, n=w["weld_symbol"]: texts(SW, n)) == ([size, ""] if above else ["", size])
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_tolerance_inside_a_hole_callout(tmp_path: Path):
    """A fit goes on the diameter of a Hole Wizard callout, a tolerance on a size named, and the other sizes stay as they are."""

    async def body(c: Session):
        await plate(c, 80, 60, 20)
        await c.call("hole", kind="counterbore", size="M5", positions=[[0, 20, 0]])
        await c.call("save_document", path="callout.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", scale="1:1", isometric=False)
            top = named(d, "Top")

            def row(r: dict) -> dict:
                return next(n for n in r["dimensions"] if n.get("sizes"))

            first = row(await c.call("view_dimensions", view=top))
            sizes = {s["name"]: s["value"] for s in first["sizes"]}
            bore = next(v for n, v in sizes.items() if n.endswith("diameter"))
            depth = next(n for n in sizes if n.endswith("depth"))
            assert bore == pytest.approx(5.5, abs=0.31), sizes  # clearance hole for M5, close to loose
            r = row(await c.call("view_dimensions", view=top, tolerance={first["name"]: {"type": "fit", "hole": "H7"}}))
            assert "H7" in r["text"] and r["text"].replace("H7", "").split() == first["text"].split(), (first["text"], r["text"])
            held = [s.get("tolerance") for s in r["sizes"] if s["name"].endswith("diameter")]
            assert held[0] == {"type": "fit", "hole": "H7", "shaft": None, "fit_limits_mm": {"hole": [0.0, 0.012]}} and held[1] is None, r  # ISO 286: H7 over 3 to 6 mm
            r = row(await c.call("view_dimensions", view=top, tolerance={first["name"]: {"plus": 0.1, "of": depth}}))
            assert "±" in r["text"] and "H7" in r["text"]
            error = await c.fails("view_dimensions", view=top, tolerance={first["name"]: {"plus": 0.1, "of": "slot width"}})
            assert depth in error
            r = row(await c.call("view_dimensions", view=top, tolerance={first["name"]: {"type": "bilateral", "plus": 0.1, "minus": 0.05}}))
            assert "+0.10" in r["text"] and "-0.05" in r["text"], r["text"]  # the lower one is written with its sign
            r = row(await c.call("view_dimensions", view=top, tolerance={first["name"]: {"type": "fit_with_tolerance", "hole": "H7"}}))
            held = next(s["tolerance"] for s in r["sizes"] if s["name"].endswith("diameter"))
            assert "0.012" in r["text"] and (held["plus"], held["minus"]) == (0.012, 0) and "warning" not in held, r
            await c.call("save_document", path="callout.slddrw")
            await c.call("close_document")
            await c.call("open_document", path="callout.slddrw")
            kept = row(await c.call("view_dimensions", view=top))
            assert (kept["text"], kept["sizes"]) == (r["text"], r["sizes"])
            r = row(await c.call("view_dimensions", view=top, tolerance={first["name"]: {"type": "none"}, }))
            assert "H7" not in r["text"]
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_wizard_holes_are_given_by_their_callouts(tmp_path: Path):
    """Two counterbores in a pattern: with their callout no size of the plate is missing; without it the hole is, once."""

    async def body(c: Session):
        await plate(c, 80, 60, 20)
        hole = (await c.call("hole", kind="counterbore", size="M5", positions=[[-20, 20, 0]]))["feature"]
        await c.call("linear_pattern", features=[hole], direction="edge@0,20,30", count=2, spacing=40)
        await c.call("save_document", path="wizard.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", scale="1:1", isometric=False)
            top = named(d, "Top")

            def callout(SW):
                from solidworks_mcp import tools_drawing as td

                return next(((dd, name) for name, dd, _ in td._view_dims(sheet_view(SW, top)) if dd.IsHoleCallout()), None)

            def take_off(SW):
                from solidworks_mcp import tools_drawing as td

                return td._delete(SW.active("drawing"), SW.cast(callout(SW)[0].GetAnnotation(), "IAnnotation"))

            r = await c.call("drawing_check")
            assert "missing_dimension" not in kinds(r), r
            assert solidworks(take_off)
            missing = [p for p in (await c.call("drawing_check"))["problems"] if p["kind"] == "missing_dimension"]
            assert len(missing) == 1 and hole in missing[0]["what"] and "hole_callout" in missing[0]["fix"], missing
            await c.call("drawing_dimension", view=top, refs=["edge@-15,20,0"], kind="hole_callout")
            r = await c.call("drawing_check")
            assert "missing_dimension" not in kinds(r), r
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_a_mirrored_pattern_leads_back_to_its_hole(tmp_path: Path):
    """The callout on a hole that a mirror made of a copy in a pattern gives the sizes of the hole both came from."""

    async def body(c: Session):
        await plate(c, 80, 60, 20)
        hole = (await c.call("hole", kind="counterbore", size="M5", positions=[[-30, 20, 20]]))["feature"]
        pattern = (await c.call("linear_pattern", features=[hole], direction="edge@0,20,30", count=2, spacing=20))["feature"]
        await c.call("mirror", plane="plane:Front", features=[pattern])
        await c.call("save_document", path="mirrored.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", scale="1:1", isometric=False, annotations=False)
            top = named(d, "Top")
            missing = lambda r: [p for p in r["problems"] if p["kind"] == "missing_dimension" and hole in p["what"]]
            assert missing(await c.call("drawing_check"))
            await c.call("drawing_dimension", view=top, refs=["edge@-5,20,-20"], kind="hole_callout")  # the rim of the counterbore at x -10, z -20

            def features(SW) -> list[tuple]:
                from solidworks_mcp import tools_check as tc
                from solidworks_mcp import tools_drawing as td

                dd = next(dd for _, dd, _ in td._view_dims(sheet_view(SW, top)) if dd.IsHoleCallout())
                edges = SW.cast(dd.GetAnnotation(), "IAnnotation").GetAttachedEntities3() or []
                name = lambda f: SW.cast(f, "IFeature").Name if f is not None else None
                return [(name(f.GetFeature()), name(f.GetPatternSeedFeature()), [name(p) for p in SW.cast(f.GetFeature(), "IFeature").GetParents() or []])
                        for e in edges for f in td._beside(SW.cast(e, "IEdge"))] + [sorted(tc._called_out(dd))]

            print("faces at the callout (feature, seed of the pattern, parents), features found:", solidworks(features))
            r = await c.call("drawing_check")
            assert not missing(r), r
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_a_fit_in_a_callout_after_the_hole_changed(tmp_path: Path):
    """H7 is +0.012 at 5.5 mm and +0.018 at 11 mm. When SolidWorks leaves the old limit in the callout, the listing and the check say so."""

    async def body(c: Session):
        await plate(c, 80, 60, 20)
        hole = (await c.call("hole", kind="counterbore", size="M5", positions=[[0, 20, 0]]))["feature"]
        await c.call("save_document", path="grown.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", scale="1:1", isometric=False, save_as="grown.slddrw")
            top = named(d, "Top")

            async def bore(**change) -> tuple[str, dict]:
                r = await c.call("view_dimensions", view=top, **change)
                row = next(n for n in r["dimensions"] if n.get("sizes"))
                return row["name"], next(s for s in row["sizes"] if s["name"].endswith("diameter"))

            outdated = lambda r: [p for p in r["problems"] if p["kind"] == "tolerance_outdated"]
            name, _ = await bore()
            fit = {name: {"type": "fit_with_tolerance", "hole": "H7"}}
            _, held = await bore(tolerance=fit)
            assert (held["tolerance"]["plus"], held["tolerance"]["minus"]) == (0.012, 0) and "warning" not in held["tolerance"], held
            assert not outdated(await c.call("drawing_check"))
            await c.call("activate_document", name="grown.sldprt")
            await c.call("edit_feature", feature=hole, size="M10")
            await c.call("activate_document", name="grown.slddrw")
            await c.call("rebuild")
            _, held = await bore()
            print("the fit after the hole went from M5 to M10:", held)
            assert held["value"] == pytest.approx(11, abs=0.6) and held["tolerance"]["hole"] == "H7", held
            follows = held["tolerance"].get("plus") == 0.018
            r = await c.call("drawing_check")
            assert len(outdated(r)) == (0 if follows else 1) and ("+0.018/0 at" in held["tolerance"].get("warning", "")) is not follows, (held, r)
            _, held = await bore(tolerance=fit)
            assert held["tolerance"]["plus"] == 0.018 and "warning" not in held["tolerance"], held
            assert not outdated(await c.call("drawing_check"))
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_what_broken_section_and_detail_views_draw(tmp_path: Path):
    """Where a bar is in a view broken off centre, in a section and in a detail: within the outline, at the size drawn, and without
    a fault in the check, whether SolidWorks tells its edges as they are drawn there or as they are in the whole part."""

    async def body(c: Session):
        await plate(c, 400, 30, 20)
        await holes(c, 20, (180, 0, 5))
        await c.call("save_document", path="long.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A2", scale="1:2", isometric=False, annotations=False)
            top, front = named(d, "Top"), named(d, "Front")
            cut = (await c.call("section_view", view=top, offset=180))["section_view"]
            detail = (await c.call("detail_view", view=top, center=[180, 20, 0], radius=10, scale="2:1"))["view"]
            whole = solidworks(lambda SW: drawn(SW, front))
            assert size(whole) == pytest.approx((200, 10), abs=0.3)
            await c.call("broken_view", view=front, start=[-150, 10, 15], end=[0, 10, 15])  # 75 mm of the 200 on the sheet, 10 mm of gap instead

            def lines(SW, view: str) -> tuple:
                from solidworks_mcp import tools_check as tc
                from solidworks_mcp import tools_drawing as td

                v = sheet_view(SW, view)
                told = tc.bounds([p for line in tc._edges(v) for p in line])
                return [round(1000 * x, 2) for x in td._outline(v)], [round(1000 * x, 2) for x in told], drawn(SW, view), tc._drawn(v)[1] is None

            found = {n: solidworks(lambda SW, n=n: lines(SW, n)) for n in (front, cut, detail)}
            for n, (outline, told, box, elsewhere) in found.items():
                print(f"{n}: outline {outline}, edges told {told}, box taken {box}, edges left out {elsewhere}")
            for outline, _, box, _ in found.values():
                assert all(a <= b + 0.3 for a, b in zip((*outline[:2], *box[2:]), (*box[:2], *outline[2:]))), found
            assert size(found[front][2]) == pytest.approx((135, 10), abs=0.6), found
            assert size(found[cut][2]) == pytest.approx((10, 15), abs=0.3), found
            r = await c.call("drawing_check")
            assert not {"outside_area", "views_overlap", "line_through_text"} & set(kinds(r)), r
            left_out = [n for n, (*_, elsewhere) in found.items() if elsewhere]
            assert ("Texts on edges of the part are not found in" in r["note"]) is bool(left_out) and all(n in r["note"] for n in left_out), r
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_view_cropped_and_whole_again(tmp_path: Path):
    """A crop of radius 20 leaves 40 x 40 mm of the view; false brings the whole view back."""

    async def body(c: Session):
        await plate(c, 160, 60, 10)
        await c.call("save_document", path="crop.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", scale="1:1", isometric=False)
            top = named(d, "Top")
            x0, y0, x1, y1 = next(v["outline_mm"] for v in d["views"] if v["name"] == top)
            assert "covers" in await c.fails("edit_view", view=top, crop=[x0 - 60, y0, 10])
            assert "call of its own" in await c.fails("edit_view", view=top, crop=[(x0 + x1) / 2, (y0 + y1) / 2, 20], scale="1:2")
            r = await c.call("edit_view", view=top, crop=[(x0 + x1) / 2, (y0 + y1) / 2, 20])
            assert size(r["outline_mm"]) == pytest.approx((60, 60), abs=1)  # SolidWorks keeps 10 mm of air on every side
            assert size(solidworks(lambda SW: drawn(SW, top))) == pytest.approx((40, 40), abs=0.3)
            assert "cropped already" in await c.fails("edit_view", view=top, crop=[(x0 + x1) / 2, (y0 + y1) / 2, 10])
            r = await c.call("edit_view", view=top, crop=False)
            assert r["outline_mm"] == pytest.approx([x0, y0, x1, y1], abs=0.5)
            strip = [[x0 + 50, y0 - 10], [x0 + 90, y0 - 10], [x0 + 90, y1 + 10], [x0 + 50, y1 + 10]]  # taller than the view
            await c.call("edit_view", view=top, crop=strip)
            assert size(solidworks(lambda SW: drawn(SW, top))) == pytest.approx((40, 60), abs=0.3)
            r = await c.call("edit_view", view=top, crop=False)
            assert r["outline_mm"] == pytest.approx([x0, y0, x1, y1], abs=0.5)
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_whole_view_again_keeps_section_and_line(tmp_path: Path):
    """A cropped view with a cutting line and a line of the user's: only the crop goes. SolidWorks crops no view that a detail was
    made from, which leaves nothing behind."""

    async def body(c: Session):
        await plate(c, 160, 60, 10)
        await holes(c, 10, (-30, 0, 5))
        await c.call("save_document", path="keep.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A2", scale="1:1", isometric=False)
            top = named(d, "Top")
            await c.call("section_view", view=top)
            x0, y0, x1, y1 = next(v["outline_mm"] for v in (await c.call("drawing_views"))["views"] if v["name"] == top)
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2

            def own_line(SW):
                from solidworks_mcp import tools_drawing as td

                doc = SW.active("drawing")
                drw = SW.drawing(doc)
                v = td._view(drw, top)
                p, q = (td._view_sketch_xy(v, x / 1000, cy / 1000) for x in (cx - 20, cx + 20))
                with td._sketching(doc, drw, v) as made:
                    td._sketched(doc, made, lambda sm: [sm.CreateLine(*p, 0, *q, 0)], "line")

            solidworks(own_line)
            before = solidworks(lambda SW: drawn_in(SW, top))
            await c.call("edit_view", view=top, crop=[cx, cy, 28])
            assert size(solidworks(lambda SW: drawn(SW, top))) == pytest.approx((56, 56), abs=0.6)  # an arc comes as a polygon
            print("segments in the view (kind, construction): before", before, "cropped", solidworks(lambda SW: drawn_in(SW, top)))
            names = {v["name"] for v in (await c.call("drawing_views"))["views"]}
            r = await c.call("edit_view", view=top, crop=False)
            assert r["outline_mm"] == pytest.approx([x0, y0, x1, y1], abs=0.5) and "warning" not in r
            assert solidworks(lambda SW: drawn_in(SW, top)) == before
            assert {v["name"] for v in (await c.call("drawing_views"))["views"]} == names
            await c.call("detail_view", view=top, center=[-30, 10, 0], radius=12)
            assert "a detail view was made from it" in await c.fails("edit_view", view=top, crop=[cx, cy, 28])
            assert solidworks(lambda SW: drawn_in(SW, top)) == before
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_second_position_over_a_view(tmp_path: Path):
    """An arm that slides 180 mm to the right in another configuration, 50 mm past the end of its base, shows there too, and the
    assembly gets no new configuration."""

    async def body(c: Session):
        await plate(c, 60, 20, 10)
        await c.call("save_document", path="arm.sldprt")
        await plate(c, 200, 60, 10)
        await c.call("save_document", path="base.sldprt")
        await c.call("new_document", kind="assembly")
        await c.call("insert_component", path="base.sldprt", position=[0, 0, 0], fix=True)
        await c.call("insert_component", path="arm.sldprt", position=[0, 30, 0])
        await c.call("add_mate", type="coincident", refs=["face@base-1/0,10,0", "face@arm-1/0,30,0"], alignment="anti_aligned")
        await c.call("add_mate", type="coincident", refs=["face@base-1/0,5,30", "face@arm-1/0,15,10"], alignment="aligned")
        await c.call("add_mate", type="distance", refs=["face@base-1/-100,5,0", "face@arm-1/-30,15,20"], distance=10, flip=True)  # to the inside of the base
        await c.call("save_document", path="slide.sldasm")
        await c.call("configurations", action="add", name="Out")
        await c.call("set_dimensions", values={"D1@Distance1": 190}, configurations=["Out"])
        await c.call("configurations", action="activate", name="Default")
        await c.call("save_document")
        try:
            names = solidworks(lambda SW: list(SW.active("assembly").GetConfigurationNames()))
            d = await c.call("create_drawing", sheet="A3", scale="1:2", isometric=False)
            front = named(d, "Front")
            await c.fails("edit_view", view=front, alternate_position="Halfway")
            assert "already" in await c.fails("edit_view", view=front, alternate_position=solidworks(lambda SW: sheet_view(SW, front).ReferencedConfiguration))
            x0, y0, x1, y1 = next(v["outline_mm"] for v in d["views"] if v["name"] == front)
            r = await c.call("edit_view", view=front, alternate_position="Out")

            def listed(SW) -> list[tuple]:
                from solidworks_mcp import tools_drawing as td

                views = td._sheet_views(SW.drawing(SW.active("drawing")))
                base = {v.Name: SW.cast(v.GetBaseView(), "IView") for v in views}
                return [(v.Name, v.Type, base[v.Name].Name if base[v.Name] is not None else None, td._picture_of(v, views), [round(1000 * x, 1) for x in td._outline(v)]) for v in views]

            print("views (name, type, base view, picture, outline):", rows := solidworks(listed), r)
            assert r["configuration"] == "Default" and r["alternate_position"]["configuration"] == "Out", r
            assert r["outline_mm"] == pytest.approx([x0, y0, x1 + 25, y1], abs=0.6), (x0, y0, x1, y1, r)  # at 1:2
            assert "overlaps" not in r and "also_changed" not in r, r
            assert all(picture == front for name, kind, _, picture, _ in rows if kind == 10)  # swDrawingAlternatePositionView
            check = await c.call("drawing_check")
            assert "views_overlap" not in kinds(check) and not [p for p in check["problems"] if p.get("view") == r["alternate_position"]["view"]], check
            assert solidworks(lambda SW: list(SW.cast(sheet_view(SW, front).ReferencedDocument, "IModelDoc2").GetConfigurationNames())) == names
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_bend_table(tmp_path: Path):
    """A tray with four flanges: a header and four rows with 90 degrees and the radius 2; refused on a view that is not flat."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        await c.call("start_sketch", on="plane:Top")
        await c.call("sketch", entities=[{"type": "rectangle", "corner1": [-50, -30], "corner2": [50, 30]}])
        await c.call("finish_sketch")
        await c.call("sheet_metal_base", thickness=1.5, bend_radius=2)
        await c.call("edge_flange", edges=["edge@0,0,30", "edge@0,0,-30"], length=15)
        await c.call("edge_flange", edges=["edge@50,0,0", "edge@-50,0,0"], length=15)
        await c.call("save_document", path="tray.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", scale="1:1", isometric=False)
            assert "flat pattern" in await c.fails("drawing_table", kind="bend", view=d["views"][0]["name"])
            flat = (await c.call("add_view", orientation="flat_pattern", scale="1:2"))["view"]
            r = await c.call("drawing_table", kind="bend", view=flat)
            assert r["bends"] == 4 and "warning" not in r and r["row_count"] == 5, r
            for line in r["rows"][1:]:
                assert any(cell.startswith("90") for cell in line) and any(cell.startswith(("2", "R2")) for cell in line), line
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)
