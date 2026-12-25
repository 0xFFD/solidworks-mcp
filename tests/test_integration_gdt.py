"""Fits, frames as data, named annotation views and DimXpert values against a real SolidWorks: what is set is read back
from the model or the drawing and compared with numbers worked out by hand."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()


def solidworks(read):
    """read(SW) in this process, for facts about the model that no tool reports."""
    from solidworks_mcp.com import SW, on_com

    return on_com(lambda: read(SW))


def frames(SW) -> list[str]:
    """The feature control frames of the active document as SolidWorks keeps them: the data of the segments of each."""
    out = []
    a = SW.active().GetFirstAnnotation2()
    while a is not None:
        a = SW.cast(a, "IAnnotation")
        if a.GetType() == SW.C.swGTol:
            gt = SW.cast(a.GetSpecificAnnotation(), "IGtol")
            segments = [SW.cast(gt.GetFrame(i + 1), "IGtolFrame") for i in range(gt.GetFrameCount())]
            out.append(" ".join(re.sub(r">\s+<", "><", s.GetSymbolXml()) for s in segments if s is not None))
        a = a.GetNext3()
    return out


async def plate(c: Session, circles: list[tuple[float, float, float]], w: float = 80, d: float = 50, h: float = 10):
    """A w x d x h block from the origin along +X and -Z, with holes (x, z, diameter) through it."""
    await c.call("new_document", kind="part")
    await c.call("start_sketch", on="plane:Top")
    await c.call("sketch", entities=[{"type": "rectangle", "corner1": [0, 0], "corner2": [w, d]}])
    await c.call("finish_sketch")
    await c.call("extrude", depth=h)
    await c.call("start_sketch", on=f"face@{w / 2 + 1},{h},{-d / 2 - 1}")
    await c.call("sketch", coords="model", entities=[{"type": "circle", "center": [x, h, z], "diameter": dia} for x, z, dia in circles])
    await c.call("finish_sketch", fully_define=True)
    await c.call("extrude", cut=True, end="through_all")


HOLES = [(x, z, 6.6) for x in (15, 65) for z in (-15, -35)]
DATUMS = ["face@40,0,-25", "face@40,5,0", "face@0,5,-25"]


def test_annotation_views_have_names(tmp_path: Path):
    """A view named when it is made and one renamed keep their names in the file; a name that is taken changes nothing."""

    async def body(c: Session):
        await plate(c, HOLES)
        try:
            await c.call("add_datum", face="face@40,10,-25", label="A")
            await c.call("add_geometric_tolerance", face="face@10,10,-25", characteristic="flatness", tolerance=0.05)
            there = [a["name"] for v in (await c.call("annotation_views"))["views"] for a in v["annotations"]]
            assert len(there) == 2
            made = await c.call("annotation_views", action="create", direction="top", annotations=there, name="INSPECTION HOLES")
            assert made["name"] == "INSPECTION HOLES" and made["annotations"] == sorted(there) and "warning" not in made
            await c.call("annotation_views", action="create", direction="front", name="Prüfung Ø6,6")

            async def names():
                return [v["name"] for v in (await c.call("annotation_views"))["views"]]

            before = await names()
            assert before[-2:] == ["INSPECTION HOLES", "Prüfung Ø6,6"]
            for name, says in (("INSPECTION HOLES", "already"), ("Sketch1", "already"), (" ", "is a text")):
                assert says in await c.fails("annotation_views", action="rename", view="Prüfung Ø6,6", name=name)
                assert says in await c.fails("annotation_views", action="create", direction="left", name=name)
            assert "No annotation view" in await c.fails("annotation_views", action="rename", view="OP20", name="OP30")
            assert "keeps its name" in await c.fails("annotation_views", action="rename", view=0, name="OP30")
            assert await names() == before
            for i in range(20):  # nothing is lost or left behind by many calls
                await c.call("annotation_views", action="rename", view=len(before) - 1, name=f"OP{i}")
            assert await names() == [*before[:-1], "OP19"]
            path = (await c.call("save_document", path="named.sldprt"))["path"]
            await c.call("close_document")
            await c.call("open_document", path=path)
            after = (await c.call("annotation_views"))["views"]
            assert [v["name"] for v in after] == [*before[:-1], "OP19"]
            assert sorted(a["name"] for a in after[-2]["annotations"]) == sorted(there)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_an_unequal_zone_is_data_of_the_frame(tmp_path: Path):
    """0.4 with 0.1 of it outside the true profile, alone and together with what else a profile frame can say: SolidWorks
    keeps the number, also in the file, and the drawing shows it once."""

    async def body(c: Session):
        await plate(c, HOLES)
        try:
            await c.call("add_datum", face="face@40,0,-25", label="A")
            await c.call("save_document", path="uneven.sldprt")
            frame = {"face": "face@40,10,-25", "characteristic": "profile_surface", "tolerance": 0.4, "datums": ["A"], "unequal": 0.1}
            out = await c.call("add_geometric_tolerance", **frame)
            assert out["unequal_mm"] == pytest.approx(0.1) and out["feature_control_frame"] == "|profile_surface|0.4(U)0.1|A"
            assert (await c.call("add_geometric_tolerance", **frame, applies_to="all_around"))["applies_to"] == "all_around"
            both = await c.call("add_geometric_tolerance", **frame, composite={"tolerance": 0.2, "datums": ["A"]})
            assert both["unequal_mm"] == pytest.approx(0.1) and both["composite_lower"] == "|profile_surface|0.2|A"

            def zones(SW):
                return [(re.findall(r"<PrimaryToleranceValue>([^<]*)", x), re.findall(r"<OutsideDisposition>([^<]*)", x)) for x in frames(SW)]

            kept = solidworks(zones)
            assert sorted(kept) == [(["0.4"], ["0.1"]), (["0.4"], ["0.1"]), (["0.4", "0.2"], ["0.1"])]
            listed = [a["text"] for v in (await c.call("annotation_views"))["views"] for a in v["annotations"] if a["kind"] == "feature_control_frame"]
            assert listed == ["0.4(U)0.1|A"] * 3
            path = (await c.call("save_document"))["path"]
            await c.call("close_document")
            await c.call("open_document", path=path)
            assert solidworks(zones) == kept
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_fits_are_checked_and_their_limits_given(tmp_path: Path):
    """20 H7/g6 has a clearance of 0.007 to 0.041; SolidWorks' own deviations are the same; a mistyped class changes nothing."""

    async def body(c: Session):
        await plate(c, [(40, -25, 20)])
        await c.call("save_document", path="bore.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", isometric=False, scale="1:1")
            rows = {(r["name"], r["value"]): v["name"] for v in d["views"] for r in (await c.call("view_dimensions", view=v["name"]))["dimensions"]}
            (bore, _), view = next((k, v) for k, v in rows.items() if k[1] == pytest.approx(20))
            seen = (await c.call("view_dimensions", view=view, tolerance={bore: {"type": "fit_with_tolerance", "hole": "H7"}}))["dimensions"]
            tol = next(r["tolerance"] for r in seen if r["name"] == bore)
            assert tol["fit_limits_mm"] == {"hole": [0, 0.021]} and (tol["plus"], tol["minus"]) == (0.021, 0) and "warning" not in tol
            assert "'QQ9' is not an ISO 286 class" in await c.fails("view_dimensions", view=view, tolerance={bore: {"type": "fit", "hole": "QQ9"}})
            assert "class for a shaft" in await c.fails("view_dimensions", view=view, tolerance={bore: {"type": "fit", "hole": "h7"}})
            again = (await c.call("view_dimensions", view=view))["dimensions"]
            assert next(r["tolerance"] for r in again if r["name"] == bore) == tol
            pair = (await c.call("view_dimensions", view=view, tolerance={bore: {"type": "fit", "hole": "H7", "shaft": "g6"}}))["dimensions"]
            assert next(r["tolerance"] for r in pair if r["name"] == bore)["fit_limits_mm"] == {
                "hole": [0, 0.021], "shaft": [-0.02, -0.007], "clearance": [0.007, 0.041]}
        finally:
            await c.call("close_document")
            await c.call("close_document", name="bore.SLDPRT")

    run(tmp_path, body)


def test_dimxpert_values_and_single_changes(tmp_path: Path):
    """A scheme with the values asked for; one geometric tolerance and one size changed together, kept in the file, and
    nothing changed when one of several is refused; on an inch part the frame holds inches and the answer millimetres."""

    async def body(c: Session):
        await plate(c, HOLES)
        try:
            out = await c.call("dimxpert", datums=DATUMS, values={"form": 0.03, "second_plane": 0.05, "third_plane": 0.07, "position": 0.08})
            assert out["values_mm"]["position"] == 0.08 and out["values_mm"]["runout"] == 0.0254  # not given: what the document has

            def tolerances(answer):
                return {a["name"]: a["tolerance"] for a in answer["annotations"] if "tolerance" in a}

            was = tolerances(out)
            assert sorted(was.values()) == [0.03, 0.05, 0.07, 0.08]
            flat, pos = (next(n for n in was if n.startswith(k)) for k in ("Flatness", "Position"))
            hole = next(a["name"] for a in out["annotations"] if a["kind"] == "Diameter")
            assert "is a geometric tolerance" in await c.fails("dimxpert", action="set_tolerance", tolerances={flat: {"tolerance": 0.02}, pos: {"plus": 0.1}})
            assert "takes {'plus'" in await c.fails("dimxpert", action="set_tolerance", tolerances={flat: {"tolerance": 0.02}, hole: {"tolerance": 0.1}})
            assert "is a datum" in await c.fails("dimxpert", action="set_tolerance", tolerances={
                next(a["name"] for a in out["annotations"] if a["kind"] == "Datum"): {"tolerance": 0.1}})
            assert tolerances(await c.call("dimxpert", action="list")) == was
            new = await c.call("dimxpert", action="set_tolerance", tolerances={pos: {"tolerance": 0.12}, hole: {"plus": 0.05, "minus": 0}})
            assert tolerances(new) == {**was, pos: 0.12}
            size = next(a for a in new["annotations"] if a["name"] == hole)
            assert (size["plus"], size["minus"]) == (0.05, 0)
            path = (await c.call("save_document", path="scheme.sldprt"))["path"]
            await c.call("close_document")
            await c.call("open_document", path=path)
            assert tolerances(await c.call("dimxpert", action="list")) == {**was, pos: 0.12}
            shown = next(x for x in solidworks(frames) if "GTOL-POSI" in x)
            assert "<PrimaryToleranceValue>0.12<" in shown and "<PrimaryRangeSymbol>phi<" in shown and "<MaximumMaterialCondition>true<" in shown
            assert re.findall("<DatumLetter>(.)", shown) == ["A", "B", "C"]

            await c.call("document_settings", units="ips")
            out = await c.call("dimxpert", datums=DATUMS, values={"position": 0.254})
            pos = next(a["name"] for a in out["annotations"] if a["kind"] == "Position")
            assert tolerances(out)[pos] == 0.254 and sorted(a["nominal"] for a in out["annotations"] if a["kind"] == "DistanceBetween") == pytest.approx([10, 50, 80], abs=1e-3)
            assert tolerances(await c.call("dimxpert", action="set_tolerance", tolerances={pos: {"tolerance": 0.127}}))[pos] == 0.127
            assert "<PrimaryToleranceValue>.005<" in next(x for x in solidworks(frames) if "GTOL-POSI" in x)
        finally:
            await c.call("close_document")

    run(tmp_path, body)
