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


def covers(SW) -> list[dict]:
    """What each feature control frame of the active document is for, as SolidWorks has it, in the order they were made."""
    out = []
    a = SW.active().GetFirstAnnotation2()
    while a is not None:
        a = SW.cast(a, "IAnnotation")
        if a.GetType() == SW.C.swGTol:
            gt = SW.cast(a.GetSpecificAnnotation(), "IGtol")
            out.append((a.GetName(), {"all around": bool(gt.GetAllAroundThisSide()), "all over": hasattr(gt, "GetAllOver") and bool(gt.GetAllOver()),
                                      "between": [gt.GetBetweenTwoPointsText(i) for i in (0, 1)] if gt.GetBetweenTwoPoints() else None,
                                      "bent": a.GetLeaderStyle() == SW.C.swBENT or bool(a.GetLeaderPerpendicular()),
                                      "composite": bool(gt.GetCompositeFrame()), "zone": tuple(gt.GetPTZHeight2(1, 1))}))
        a = a.GetNext3()
    return [row for _, row in sorted(out, key=lambda r: int(re.sub(r"\D", "", r[0]) or 0))]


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
            path = (await c.call("save_document", path="named.sldprt"))["saved"]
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

            assert [f["all around"] for f in solidworks(covers)] == [False, True, False]  # the frame became data after it was put all around
            kept = solidworks(zones)
            assert sorted(kept) == [(["0.4"], ["0.1"]), (["0.4"], ["0.1"]), (["0.4", "0.2"], ["0.1"])]
            listed = [a["text"] for v in (await c.call("annotation_views"))["views"] for a in v["annotations"] if a["kind"] == "feature_control_frame"]
            assert listed == ["0.4(U)0.1|A"] * 3
            path = (await c.call("save_document"))["saved"]
            await c.call("close_document")
            await c.call("open_document", path=path)
            assert solidworks(zones) == kept
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_fits_are_checked_and_their_limits_given(tmp_path: Path):
    """20 H7/g6 has a clearance of 0.007 to 0.041; SolidWorks' own deviations are the same; a mistyped class changes nothing.
    At 60 mm its table has no f10, and c8 two micrometres off ISO 286 (0.14 + 0.046)."""

    async def body(c: Session):
        await plate(c, [(60, -25, 20)])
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
            (place, _), view = next((k, v) for k, v in rows.items() if k[1] == pytest.approx(60))

            async def ask(name=place, **spec):
                seen = (await c.call("view_dimensions", view=view, **({"tolerance": {name: spec}} if spec else {})))["dimensions"]
                return next(r for r in seen if r["name"] == name)

            was = await ask()
            for kind in ("fit_with_tolerance", "fit_tolerance_only"):
                assert "upper=-0.03 and lower=-0.15" in await c.fails("view_dimensions", view=view, tolerance={place: {"type": kind, "shaft": "f10"}})
                assert await ask() == was  # put back
            off = await ask(type="fit_with_tolerance", shaft="c8")
            assert "-0.188" in off["text"] and off["tolerance"]["fit_limits_mm"] == {"shaft": [-0.186, -0.14]}, off
            assert "The sheet gives -0.14 and -0.188 mm for c8, but ISO 286 has -0.14 and -0.186" in off["tolerance"]["warning"], off
            assert "warning" not in (await ask(type="fit", shaft="c8"))["tolerance"]
            both = await ask(bore, type="fit_with_tolerance", hole="H7", shaft="g6")
            assert "0.021" not in both["text"] and "no limits on the sheet" in both["tolerance"]["warning"], both
            assert "one class" in await c.fails("view_dimensions", view=view, tolerance={bore: {"type": "fit_tolerance_only", "hole": "H7", "shaft": "g6"}})
        finally:
            await c.call("close_document")
            await c.call("close_document", name="bore.SLDPRT")

    run(tmp_path, body)


def test_fits_on_an_inch_part(tmp_path: Path):
    """An ASME part in inches has the limits of the inch table in SolidWorks: H7 at 0.75 in is +0.0008/0, where ISO 286 has
    0.021 mm. A class that is not in it can be given by its limits in whole 0.0001 in."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        await c.call("document_settings", units="ips", drafting_standard="asme")
        await c.call("start_sketch", on="plane:Top")
        await c.call("sketch", entities=[{"type": "rectangle", "corner1": [0, 0], "corner2": [50.8, 38.1]}, {"type": "circle", "center": [25.4, 19.05], "diameter": 19.05},
                                          {"type": "circle", "center": [8, 8], "diameter": 12.7}])
        await c.call("finish_sketch", fully_define=True)
        await c.call("extrude", depth=12.7)
        await c.call("save_document", path="inch.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", isometric=False, scale="1:1")
            rows = {(r["name"], r["value"]): v["name"] for v in d["views"] for r in (await c.call("view_dimensions", view=v["name"]))["dimensions"]}
            (bore, _), view = next((k, v) for k, v in rows.items() if k[1] == pytest.approx(19.05))
            (small, _), its_view = next((k, v) for k, v in rows.items() if k[1] == pytest.approx(12.7) and k[0].endswith("@Sketch1"))

            async def ask(name=bore, view=view, **spec):
                return next(r for r in (await c.call("view_dimensions", view=view, tolerance={name: spec}))["dimensions"] if r["name"] == name)

            row = await ask(type="fit_with_tolerance", hole="H7")
            tol = row["tolerance"]
            assert (tol["plus"], tol["minus"]) == (0.0203, 0) and tol["fit_limits_mm"] == {"hole": [0, 0.021]} and "+0.0008/0 in" in tol["note"], row
            assert "warning" not in tol, tol["warning"]
            assert ".0008" in row["text"], row
            assert "upper=0.06858 and lower=0.03556" in await c.fails("view_dimensions", view=view, tolerance={bore: {"type": "fit_with_tolerance", "shaft": "s8"}})
            row = await ask(small, its_view, type="fit_with_tolerance", shaft="g6")  # in steps of 0.00005 in
            assert "-0.00025/-0.00065 in" in row["tolerance"].get("note", "") and "warning" not in row["tolerance"] and ".00065" in row["text"], row
            row = await ask(type="bilateral", upper=0.06858, lower=0.03556)
            assert ".0027" in row["text"] and ".0014" in row["text"] and "warning" not in row["tolerance"], row
        finally:
            await c.call("close_document")
            await c.call("close_document", name="inch.SLDPRT")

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
            path = (await c.call("save_document", path="scheme.sldprt"))["saved"]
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


def test_dimxpert_angles_are_degrees(tmp_path: Path):
    """A block with a face at 45 degrees, a countersink of 82 and a chamfer of 45: DimXpert's angles in degrees on a mm and on
    an inch part, and in the table for an inspection too. The sizes of the countersink are shown in one text, and so are those
    of the chamfer and of a blind hole as deep as it is wide: each takes a tolerance of its own, and all stay in the file. A
    cone is no datum, and asking for it leaves the scheme alone."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "polyline", "closed": True, "points": [[0, 0], [120, 0], [120, 30], [25, 30], [0, 5]]}])
            await c.call("finish_sketch", fully_define=True)
            await c.call("extrude", depth=60)
            await c.call("hole", size="M5", kind="countersink", positions=[[80, 30, 30]], diameter=6, head_diameter=12, head_angle=82)
            await c.call("start_sketch", on="face@60,30,5")
            await c.call("sketch", coords="model", entities=[{"type": "circle", "center": [100, 30, 15], "diameter": 9}])
            await c.call("finish_sketch", fully_define=True)
            await c.call("extrude", cut=True, depth=9)
            await c.call("chamfer", distance=2, edges=["edge@120,15,60"])
            datums = ["face@60,0,20", "face@120,10,20", "face@60,10,0"]
            for units in ("mmgs", "ips"):
                await c.call("document_settings", units=units)
                out = await c.call("dimxpert", datums=datums, tolerance="plus_minus")
                angles = {a["name"]: a for a in out["annotations"] if a.get("unit") == "deg"}
                kinds = {a["kind"]: a["nominal"] for a in out["annotations"] if "nominal" in a}
                assert any(a["nominal"] == pytest.approx(82, abs=1e-3) for a in angles.values()), kinds
                assert any(a["nominal"] == pytest.approx(v, abs=1e-3) for a in angles.values() for v in (45, 135)), kinds
                assert all(min(abs(a["nominal"] - v) for v in (45, 82, 90, 135)) < 1e-3 and 0 < a["plus"] <= 5 for a in angles.values()), angles
                assert not [n for k, n in kinds.items() if "Angle" in k and k not in {a["kind"] for a in angles.values()}], kinds
                assert any(a["unit"] == "mm" and a["nominal"] == pytest.approx(12, abs=1e-3) for a in out["annotations"] if "nominal" in a), kinds  # the head
                sizes = {a["name"]: (a["plus"], a["minus"]) for a in out["annotations"] if "nominal" in a}
                shared = sorted(n for n in sizes if re.search("Sink|Chamfer|Simple", n) and not n.startswith("Distance"))
                assert [re.sub(r"\d+@.*", "", n) for n in shared] == ["ChamferAngle", "ChamferDepth", "CounterSinkAngle", "CounterSinkDiameter", "Depth", "Diameter", "Diameter"], shared
                changed = {n: (round(0.1 * i, 1), -0.05) for i, n in enumerate(shared, 1)}
                new = await c.call("dimxpert", action="set_tolerance", tolerances={n: {"plus": plus, "minus": 0.05} for n, (plus, _) in changed.items()})
                assert {a["name"]: (a["plus"], a["minus"]) for a in new["annotations"] if "nominal" in a} == {**sizes, **changed}  # the locations keep theirs
                rows = (await c.call("dimxpert", action="export_list", path="angles.csv", overwrite=True))["rows"]
                got = {(r["nominal"], r["lower"], r["upper"]) for r in rows if r.get("unit") == "deg"}
                assert got == {(a["nominal"], round(a["nominal"] + low, 4), round(a["nominal"] + high, 4)) for n, a in angles.items() for high, low in [changed.get(n, sizes[n])]}
            assert "is not a planar or cylindrical face" in await c.fails("dimxpert", datums=["face@84.5,28.2744,30"])
            await c.call("save_document", path="angles.sldprt")
            await c.call("close_document")
            await c.call("open_document", path="angles.sldprt")
            assert (await c.call("dimxpert", action="list"))["annotations"] == new["annotations"]
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def by_kind(rows: list[dict]) -> dict[tuple[str, float], tuple]:
    """(kind, nominal or tolerance) of each row of a DimXpert scheme but the datums, with its limits or what it has instead."""
    return {(r["kind"], round(r.get("nominal", r.get("tolerance", 0)), 3)): (r["plus"], r["minus"]) if "plus" in r else r.get("basic") or r.get("lower") for r in rows if "label" not in r}


def held_already(*what: dict) -> list[str | None]:
    """What the tool finds in the scheme against each of these. SolidWorks is not asked for them, which a test would find out by a message box if the tool found nothing."""

    def look(SW):
        from solidworks_mcp import tools_drawing as td

        doc = SW.active("part")
        return [td._xpert_against(td._dimxpert_part(doc), td._adding(doc, spec, 1)) for spec in what]

    return solidworks(look)


def test_single_things_on_a_dimxpert_scheme(tmp_path: Path):
    """A block 80 x 50 x 10 with a hole of 10 in the middle, four of 6.6 and a face that leaves 150 degrees to the back. Datums, sizes, places,
    an angle and frames go on one by one, and DimXpert reads the values that were asked for. C is left out of the letters, which
    DimXpert counts on for itself. What is there already, or would hold a feature twice, is refused before SolidWorks puts up a
    message box, and a call that fails leaves nothing."""

    async def body(c: Session):
        await plate(c, [*HOLES, (40, -25, 10)])
        try:
            await c.call("chamfer", distance=4, angle=30, edges=["edge@40,10,-50"])
            bottom, front, left, hole, small, slant = "face@30,0,-25", "face@40,5,0", "face@0,5,-25", "face@45,5,-25", "face@18.3,5,-15", "face@40,8,-48.845"

            async def add(*what):
                return await c.call("dimxpert", action="add", add=list(what))

            datums = [{"kind": "datum", "face": f, "label": n} for f, n in ((bottom, "A"), (left, "B"), (front, "D"), (hole, "E"))]
            out = await add({"kind": "position", "face": hole, "tolerance": 0.12, "datums": ["A", "B", "D"], "diameter_zone": True, "material_condition": "mmc"}, *datums,
                            {"kind": "size", "face": hole, "plus": 0.05, "minus": 0}, {"kind": "size", "face": small, "plus": 0.1, "minus": 0.02},
                            {"kind": "location", "from": left, "to": hole, "basic": True}, {"kind": "location", "from": front, "to": hole, "basic": True},
                            {"kind": "position", "face": small, "tolerance": 0.25, "datums": ["A", "B", "D"], "diameter_zone": True, "composite": {"tolerance": 0.08, "datums": ["A"]}},
                            {"kind": "flatness", "face": bottom, "tolerance": 0.03})
            assert len(out["added"]) == 11 and by_kind(out["annotations"]) == {
                ("Diameter", 10): (0.05, 0), ("Diameter", 6.6): (0.1, -0.02), ("DistanceBetween", 40): True, ("DistanceBetween", 25): True,
                ("Position", 0.12): None, ("Position", 0.25): 0.08, ("Flatness", 0.03): None}, out
            assert sorted(r["label"] for r in out["annotations"] if "label" in r) == ["A", "B", "D", "E"] and "the second segment is in the frame" in out["note"]
            assert any("Hole Pattern" in r["name"] for r in out["annotations"] if r.get("nominal") == 6.6)  # one of the four stands for all
            shown = next(x for x in solidworks(frames) if "<PrimaryToleranceValue>0.12<" in x)
            assert "GTOL-POSI" in shown and "phi" in shown and "<MaximumMaterialCondition>true<" in shown and re.findall("<DatumLetter>(.)", shown) == ["A", "B", "D"], shown
            shown = next(x for x in solidworks(frames) if "<PrimaryToleranceValue>0.25<" in x)
            assert "<PrimaryToleranceValue>0.08<" in shown and re.findall("<DatumLetter>(.)", shown) == ["A", "B", "D", "A"], shown

            was = out["annotations"]
            says = held_already({"kind": "datum", "face": bottom, "label": "F"}, {"kind": "size", "face": hole}, {"kind": "size", "face": "face@68.3,5,-35"}, {"kind": "location", "from": left, "to": hole, "plus": 0.1},
                                {"kind": "location", "from": left, "to": small, "plus": 0.1}, {"kind": "position", "face": small, "tolerance": 0.1, "datums": ["A"]})
            assert all(says) and ["for that already" in s for s in says] == [True, True, True, True, False, True] and "has the tolerance for where this is" in says[4], says
            for what, says in ({"kind": "datum", "face": slant, "label": "A"}, "on the model already"), ({"kind": "location", "from": slant, "to": hole}, "axis is not parallel"), ({"kind": "size", "face": bottom}, "is a plane, which has no size"):
                assert says in await c.fails("dimxpert", action="add", add=[{"kind": "datum", "face": "face@30,10,-25", "label": "F"}, what])
                assert (await c.call("dimxpert", action="list"))["annotations"] == was

            out = await add({"kind": "location", "from": bottom, "to": "face@30,10,-25", "plus": 0.2, "minus": 0.1}, {"kind": "location", "from": left, "to": "face@80,5,-25", "upper": -0.1, "lower": -0.3},
                            {"kind": "angle", "from": "face@40,3,-50", "to": slant, "plus": 0.5, "minus": 0.25}, {"kind": "datum", "face": "face@40,3,-50", "label": "G"})
            assert [r for r in out["annotations"] if r["name"] not in out["added"]] == was and [r["label"] for r in out["annotations"] if "label" in r and r["name"] in out["added"]] == ["G"], out
            two = next(r["name"] for r in was if "lower" in r)
            out = {**out, **await c.call("dimxpert", action="set_tolerance", tolerances={two: {"tolerance": 0.2, "lower": 0.05}})}
            rows = by_kind(out["annotations"])
            assert ("Position", 0.25) not in rows and rows["Position", 0.2] == 0.05
            assert len(out["added"]) == 4 and (rows["DistanceBetween", 10], rows["DistanceBetween", 80], rows["AngleBetween", 150]) == ((0.2, -0.1), (-0.1, -0.3), (0.5, -0.25)), out
            says = held_already({"kind": "location", "from": "face@30,10,-25", "to": bottom, "plus": 0.1}, {"kind": "datum", "face": slant, "label": "F"}, {"kind": "location", "from": small, "to": "face@80,5,-25", "plus": 0.1})
            assert "for that already" in says[0] and "holds this already with its limits" in says[1] and "holds the face given as to with its limits already" in says[2], says
            await c.call("save_document", path="single.sldprt")
            await c.call("close_document")
            await c.call("open_document", path="single.sldprt")
            assert (await c.call("dimxpert", action="list"))["annotations"] == out["annotations"]
            listed = await c.call("dimxpert", action="export_list", path="single.csv")
            got = {(r["type"], *(r.get(k) for k in ("nominal", "lower", "upper"))) for r in listed["rows"]}
            assert {("Distance between (basic)", 40.0, None, None), ("Diameter", 10.0, 10.0, 10.05), ("Angle between", 150.0, 149.75, 150.5), ("Position Ø, lower segment", None, None, 0.05)} <= got, got

            place, frame = (next(r["name"] for r in out["annotations"] if (r.get("nominal"), r.get("tolerance")) == v) for v in ((80, None), (None, 0.12)))
            datum = next(r["name"] for r in out["annotations"] if r.get("label") == "D")
            assert "refers to datum D" in await c.fails("dimxpert", action="remove", remove=[datum])
            left_over = await c.call("dimxpert", action="remove", remove=[place, frame])
            assert left_over["removed"] == sorted([place, frame]) and left_over["annotations"] == [r for r in out["annotations"] if r["name"] not in (place, frame)] and "warning" not in left_over

            await c.call("add_datum", face="face@80,5,-25", label="H")
            assert "H is on the model beside the scheme (add_datum)" in await c.fails("dimxpert", action="add", add=[{"kind": "position", "face": hole, "tolerance": 0.1, "datums": ["A", "H"]}])
            await c.call("add_geometric_tolerance", face="face@30,10,-25", characteristic="perpendicularity", tolerance=0.1, datums=["G"])
            back = next(r["name"] for r in out["annotations"] if r.get("label") == "G")
            assert "on the model beside the scheme, refers to datum G still" in (await c.call("dimxpert", action="remove", remove=[back]))["warning"]
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_single_things_on_equal_holes(tmp_path: Path):
    """Two of four holes at x 15 and 65, z -15 and -35 have a size and a place of their own, 15 and 50 + 15 mm from the left; the size of the other two together would be that of all four.
    The other two are the datums B and C, and a frame goes on one of them. A size of all four that is taken off leaves a pattern, which would get the frame, until nothing is left in the scheme."""

    async def body(c: Session):
        await plate(c, HOLES)
        try:
            near, far = ({"kind": "size", "face": f"face@{x + 3.3},5,-15", "alone": True, "plus": plus, "minus": 0} for x, plus in ((15, 0.05), (65, 0.1)))
            bottom, upright = {"kind": "datum", "face": "face@30,0,-25", "label": "A"}, {"kind": "perpendicularity", "face": "face@18.3,5,-35", "tolerance": 0.03, "datums": ["A"], "diameter_zone": True}
            whole = (await c.call("dimxpert", action="add", add=[bottom, {"kind": "size", "face": near["face"]}]))["added"]
            assert "@Hole Pattern" in whole[1] and len((await c.call("dimxpert", action="remove", remove=whole[1:]))["annotations"]) == 1
            await c.call("dimxpert", action="add", add=[{**near, "face": upright["face"]}])
            assert "still from what was removed, and would put the frame on all of its holes" in held_already(upright)[0]
            await c.call("dimxpert", action="remove", remove=[r["name"] for r in (await c.call("dimxpert", action="list"))["annotations"]])  # the pattern goes with the last of them
            out = await c.call("dimxpert", action="add", add=[near, far, {"kind": "location", "from": "face@0,5,-25", "to": near["face"], "plus": 0.2}, {"kind": "location", "from": near["face"], "to": far["face"], "plus": 0.3}])
            assert sorted((r["kind"], r["nominal"], r["plus"], r["minus"]) for r in out["annotations"]) == [
                ("Diameter", 6.6, 0.05, 0), ("Diameter", 6.6, 0.1, 0), ("DistanceBetween", 15, 0.2, -0.2), ("DistanceBetween", 50, 0.3, -0.3)] and not any("Pattern" in n for n in out["added"]), out
            says = held_already({"kind": "size", "face": "face@18.3,5,-35"}, {"kind": "location", "from": "face@0,5,-25", "to": far["face"]}, {"kind": "size", "face": "face@18.3,5,-35", "alone": True})
            assert "Give alone: true" in says[0] and "holds the face given as to with its limits already" in says[1] and says[2] is None, says

            one, two = ("face@18.3,5,-35", "face@68.3,5,-35")
            out = await c.call("dimxpert", action="add", add=[bottom, *({"kind": "datum", "face": f, "label": n, "alone": True} for f, n in ((one, "B"), (two, "C"))),
                                                               {"kind": "location", "from": one, "to": two, "basic": True}, upright])
            on = {re.sub(r"\d+@", "@", n) for n in out["added"]}
            assert len(on) == 5 and not any("Pattern" in n for n in on) and [r["nominal"] for r in out["annotations"] if r.get("basic")] == [50] and by_kind(out["annotations"])["Perpendicularity", 0.03] is None, out
            b, axis = (next(n.split("@")[1] for n in out["added"] if n.startswith(kind) and n.endswith(end)) for kind, end in (("Datum", "(B)"), ("Perpendicularity", "")))
            assert b == f"{axis}(B)", out
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_single_sizes_of_holes_with_one_bore(tmp_path: Path):
    """Two drilled holes of 5 and 8 deep, each with limits of its own, keep them when a tapped hole, whose drill is 5 too, gets a size: SolidWorks gives one of them its usual limits then. A counterbore and a
    countersink with bores of 5.5 are no pattern, and each has its sizes."""

    async def body(c: Session):
        await plate(c, [(5, -45, 3)], h=20)
        try:
            for hole in ({"size": "Ø5", "depth": 8, "positions": [[15, 20, -15], [65, 20, -15]]}, {"size": "M6", "kind": "tapped", "depth": 10, "positions": [[40, 20, -35]]},
                         {"size": "M5", "kind": "counterbore", "positions": [[60, 20, -35]]}, {"size": "M5", "kind": "countersink", "positions": [[20, 20, -35]]}):
                await c.call("hole", **hole)
            one, two, tapped, bore, sink = "face@17.5,16,-15", "face@67.5,16,-15", "face@42.5,16,-35", "face@62.75,3,-35", "face@22.75,3,-35"
            out = await c.call("dimxpert", action="add", add=[{"kind": "size", "face": one, "alone": True, "sizes": {"Diameter": {"plus": 0.02, "minus": 0}, "Depth": {"plus": 0.5, "minus": 0}}},
                                                               {"kind": "size", "face": two, "alone": True, "sizes": {"Diameter": {"plus": 0.01, "minus": 0}, "Depth": {"plus": 0.3, "minus": 0.1}}}])
            was = out["annotations"]
            assert sorted((r["kind"], r["nominal"], r["plus"], r["minus"]) for r in was) == [("Depth", 8, 0.3, -0.1), ("Depth", 8, 0.5, 0), ("Diameter", 5, 0.01, 0), ("Diameter", 5, 0.02, 0)], out
            out = await c.call("dimxpert", action="add", add=[{"kind": "size", "face": tapped, "alone": True}])
            assert [r for r in out["annotations"] if r["name"] not in out["added"]] == was and {(r["kind"], r["nominal"]) for r in out["annotations"] if r["name"] in out["added"]} >= {("Diameter", 5)}, out
            out = await c.call("dimxpert", action="add", add=[{"kind": "size", "face": bore}, {"kind": "size", "face": sink}])
            assert {n.split("@")[1][:11] for n in out["added"] if "(5.5)" in n} == {"CounterBore", "CounterSink"} and [r for r in out["annotations"] if r in was] == was, out
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_the_halves_of_a_bore_on_a_dimxpert_scheme(tmp_path: Path):
    """In a part from a STEP file the hole of 10 is two faces. The size on one and the frame at MMC on the other are of one hole, 40 mm from the left."""

    async def body(c: Session):
        await plate(c, [(40, -25, 10)])
        await c.call("export", path="halves.step")
        await c.call("close_document")
        await c.call("import_file", path="halves.step")
        try:
            one, other = "face@45,5,-25", "face@35,5,-25"
            out = await c.call("dimxpert", action="add", add=[
                {"kind": "datum", "face": "face@30,0,-25", "label": "A"}, {"kind": "size", "face": one, "plus": 0.05, "minus": 0}, {"kind": "location", "from": "face@0,5,-25", "to": other, "basic": True},
                {"kind": "position", "face": other, "tolerance": 0.12, "datums": ["A"], "diameter_zone": True, "material_condition": "mmc"}])
            assert by_kind(out["annotations"]) == {("Diameter", 10): (0.05, 0), ("DistanceBetween", 40): True, ("Position", 0.12): None}, out
            assert len({n.split("@")[1].partition("(")[0] for n in out["added"] if not n.startswith("Datum")}) == 1, out
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_frames_of_every_kind_on_a_dimxpert_scheme(tmp_path: Path):
    """Those that DimXpert puts on planes and on holes and bosses, in one call before the datums they refer to: it has the values that were asked
    for, and has them when the part is opened again. A runout to a plane, and MMC without the size it goes by, it takes out of the scheme
    when the part is rebuilt, which leaves nothing in the model either."""

    async def body(c: Session):
        await plate(c, [(20, -25, 10)])
        try:
            bottom, left, top, slant, boss, hole, bore = "face@30,0,-25", "face@0,5,-25", "face@5,10,-5", "face@40,8,-48.845", "face@68,14,-25", "face@25,5,-25", "face@64,5,-25"
            await c.call("start_sketch", on=top)
            await c.call("sketch", coords="model", entities=[{"type": "circle", "center": [60, 10, -25], "diameter": 16}])
            await c.call("finish_sketch", fully_define=True)
            await c.call("extrude", depth=8)
            await c.call("start_sketch", on="face@60,18,-25")
            await c.call("sketch", coords="model", entities=[{"type": "circle", "center": [60, 18, -25], "diameter": 8}])
            await c.call("finish_sketch", fully_define=True)
            await c.call("extrude", cut=True, end="through_all")
            await c.call("chamfer", distance=4, angle=30, edges=["edge@40,10,-50"])

            def frame(kind, face, tolerance, *datums, **more):
                return {"kind": kind, "face": face, "tolerance": tolerance, "datums": list(datums), **more}

            async def add(*what):
                return await c.call("dimxpert", action="add", add=list(what))

            def shown(SW):
                return sorted((a.GetName(), a.GetType()) for a in SW.cast_all(SW.cast(SW.active().Extension, "IModelDocExtension").GetAnnotations() or [], "IAnnotation"))

            upright = frame("perpendicularity", hole, 0.05, "A", diameter_zone=True, material_condition="mmc")
            await add({"kind": "datum", "face": bottom, "label": "A"})
            was = solidworks(shown)
            axis = {"kind": "datum", "face": bore, "label": "C"}
            for what, says in (([upright], "add {'kind': 'size'"), ([axis, frame("position", hole, 0.12, "A", "C(M)")], "add the size of that hole or boss"), ([frame("circular_runout", boss, 0.09, "A")], "A runout goes round an axis")):
                refused = await c.fails("dimxpert", action="add", add=what)
                assert says in refused and "Nothing was added" in refused, refused
                assert solidworks(shown) == was and [r["label"] for r in (await c.call("dimxpert", action="list"))["annotations"]] == ["A"]
            refused = await c.fails("dimxpert", action="add", add=[frame("parallelism", top, 0.07, "A"), frame("parallelism", top, 0.06, "A")])
            assert "entry 2 (parallelism): the scheme has Parallelism" in refused and solidworks(shown) == was, refused

            out = await add(frame("perpendicularity", left, 0.06, "A"), frame("parallelism", top, 0.07, "A"), frame("angularity", slant, 0.08, "A"), frame("cylindricity", boss, 0.02),
                            frame("circular_runout", boss, 0.09, "C"), frame("profile_surface", slant, 0.11, "A", "B", composite={"tolerance": 0.04, "datums": ["A"]}), upright,
                            {"kind": "size", "face": hole, "plus": 0.05, "minus": 0}, {"kind": "datum", "face": left, "label": "B"}, axis)
            assert by_kind(out["annotations"]) == {("Diameter", 10): (0.05, 0), ("Perpendicularity", 0.06): None, ("Parallelism", 0.07): None, ("Angularity", 0.08): None, ("Cylindricity", 0.02): None,
                                                   ("CircularRunout", 0.09): None, ("Surface Profile", 0.11): 0.04, ("Perpendicularity", 0.05): None}, out
            assert len(out["added"]) == 10 and sorted(r["label"] for r in out["annotations"] if "label" in r) == ["A", "B", "C"], out
            assert "has a material condition, which goes by Diameter" in await c.fails("dimxpert", action="remove", remove=[r["name"] for r in out["annotations"] if r["kind"] == "Diameter"])
            await c.call("save_document", path="frames.sldprt")
            await c.call("close_document")
            await c.call("open_document", path="frames.sldprt")
            assert (await c.call("dimxpert", action="list"))["annotations"] == out["annotations"]
            rows = {(r["type"], r.get("datum references"), r.get("upper")) for r in (await c.call("dimxpert", action="export_list", path="frames.csv"))["rows"]}
            assert {("Perpendicularity Ø(M)", "A", 0.05), ("Perpendicularity", "A", 0.06), ("Circular runout", "C", 0.09), ("Surface profile", "A | B", 0.11), ("Surface profile, lower segment", "A", 0.04),
                    ("Parallelism", "A", 0.07), ("Angularity", "A", 0.08)} <= rows, rows
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_frames_on_an_inch_part(tmp_path: Path):
    """A frame has four decimals of an inch: 0.12 mm is .0047 in there, which is 0.1194 mm, 0.03 is .0012 and 0.0305, and 0.25 with 0.08 below is .0098 and .0031, 0.2489 and 0.0787. Limits of sizes are kept as given."""

    async def body(c: Session):
        await plate(c, [(40, -25, 10)])
        try:
            await c.call("document_settings", units="ips")
            bottom, hole = "face@30,0,-25", "face@45,5,-25"
            out = await c.call("dimxpert", action="add", add=[
                {"kind": "datum", "face": bottom, "label": "A"}, {"kind": "size", "face": hole, "plus": 0.05, "minus": 0}, {"kind": "parallelism", "face": "face@30,10,-25", "tolerance": 0.12, "datums": ["A"]},
                {"kind": "flatness", "face": bottom, "tolerance": 0.03}, {"kind": "position", "face": hole, "tolerance": 0.25, "datums": ["A"], "diameter_zone": True, "composite": {"tolerance": 0.08}}])
            assert by_kind(out["annotations"])["Diameter", 10] == (0.05, 0) and {r["kind"]: (r["tolerance"], r.get("lower")) for r in out["annotations"] if "tolerance" in r} == {
                "Parallelism": (0.1194, None), "Flatness": (0.0305, None), "Position": (0.2489, 0.0787)}, out
            assert {t for x in solidworks(frames) for t in re.findall("<PrimaryToleranceValue>([^<]*)<", x)} == {".0047", ".0012", ".0098", ".0031"}
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_dimxpert_general_tolerances(tmp_path: Path):
    """Sizes and places without limits of their own have those of ISO 2768-1 for their length: 80 mm +/-0.3 and 10 mm +/-0.2 in
    class medium, 0.15 and 0.1 in fine; 6.6, 10 and 15 mm +/-0.5 and 50 and 80 mm +/-0.8 in coarse,
    where the spacings of the four holes, 20 and 50 mm, differ too. A scheme from a file in class fine has the class of the part that takes it over, which is said."""

    async def body(c: Session):
        await plate(c, [*HOLES, (40, -25, 10)])
        try:
            wide, hole = {"kind": "location", "from": "face@0,5,-25", "to": "face@80,5,-25"}, {"kind": "size", "face": "face@45,5,-25"}
            out = await c.call("dimxpert", action="add", add=[wide, hole], general="medium")
            assert by_kind(out["annotations"]) == {("DistanceBetween", 80): (0.3, -0.3), ("Diameter", 10): (0.2, -0.2)} and all(r["general"] for r in out["annotations"]), out
            out = await c.call("dimxpert", action="add", add=[{"kind": "location", "from": "face@30,0,-25", "to": "face@30,10,-25", "plus": 0.05}], general="fine")
            assert by_kind(out["annotations"]) == {("DistanceBetween", 80): (0.15, -0.15), ("Diameter", 10): (0.1, -0.1), ("DistanceBetween", 10): (0.05, -0.05)}, out
            with_no_width = [{"kind": "size", "face": "face@18.3,5,-15", "sizes": {"Width": {"plus": 1}}}]  # known only when it is there, and then the class is that of the call
            assert "there is no Width; the sizes are Diameter. Nothing was added" in await c.fails("dimxpert", action="add", add=with_no_width, general="medium")
            assert (await c.call("dimxpert", action="list"))["annotations"] == out["annotations"]
            size = next(r["name"] for r in out["annotations"] if r["kind"] == "Diameter")
            out = await c.call("dimxpert", action="set_tolerance", tolerances={size: {"plus": 0.03, "minus": 0}})
            assert by_kind(out["annotations"])["Diameter", 10] == (0.03, 0) and [r.get("general") for r in out["annotations"] if r["kind"] == "Diameter"] == [None], out
            await c.call("save_document", path="general.sldprt")
            await c.call("close_document")
            await c.call("open_document", path="general.sldprt")
            assert (await c.call("dimxpert", action="list"))["annotations"] == out["annotations"]

            out = await c.call("dimxpert", datums=["face@30,0,-25", *DATUMS[1:]], tolerance="plus_minus", general="coarse")
            rows = [(r["nominal"], r["plus"], r["minus"], r.get("general")) for r in out["annotations"] if "nominal" in r]
            assert {r[0] for r in rows} >= {6.6, 10, 15, 50, 80} and set(rows) == {(n, limit, -limit, True) for n in {r[0] for r in rows} for limit in [0.5 if n <= 30 else 0.8]}, out
            spacings = [r["spacing"] for r in out["annotations"] if "spacing" in r]
            assert {(round(s["nominal"], 3), s["plus"], s["minus"], s["general"]) for s in spacings} == {(20, 0.5, -0.5, True), (50, 0.8, -0.8, True)}, spacings

            await c.call("save_document", path="coarse.sldprt")
            await c.call("dimxpert", action="clear")
            out = await c.call("dimxpert", action="import_scheme", path="general.sldprt")
            assert by_kind(out["annotations"]) == {("DistanceBetween", 80): (0.8, -0.8), ("Diameter", 10): (0.03, 0), ("DistanceBetween", 10): (0.05, -0.05)}, out
            assert re.search(r"(?i)^DistanceBetween\d+@\S+\(80\) came out with other values than in general.sldprt, which has DistanceBetween\d+@\S+\(80\) \+0.15/-0.15\.", out["warning"]), out
            out = await c.call("dimxpert", action="add", add=[{"kind": "size", "face": "face@18.3,5,-15"}], general="very_coarse")
            assert by_kind(out["annotations"]) == {("DistanceBetween", 80): (1.5, -1.5), ("Diameter", 6.6): (1, -1), ("Diameter", 10): (0.03, 0), ("DistanceBetween", 10): (0.05, -0.05)}, out
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_a_dimxpert_scheme_taken_over(tmp_path: Path):
    """Into a configuration with a deeper hole beside the scheme, and from the file into a copy of it; not into a configuration that is thicker,
    whose upper face the scheme holds. The configuration it comes from keeps it, and no copy stays open."""

    async def body(c: Session):
        await plate(c, [(40, -25, 10)])
        try:
            await c.call("hole", size="Ø8", depth=5, positions=[[65, 10, -15]])
            depth = next(d["name"] for dims in (await c.call("dimensions"))["dimensions"].values() for d in dims if d["value"] == 5)
            what = [{"kind": "datum", "face": "face@30,0,-25", "label": "A"}, {"kind": "datum", "face": "face@0,5,-25", "label": "B"}, {"kind": "size", "face": "face@45,5,-25", "plus": 0.05, "minus": 0},
                    {"kind": "location", "from": "face@0,5,-25", "to": "face@45,5,-25", "basic": True}, {"kind": "location", "from": "face@30,0,-25", "to": "face@30,10,-25", "plus": 0.2, "minus": 0.1},
                    {"kind": "position", "face": "face@45,5,-25", "tolerance": 0.12, "datums": ["A", "B"], "diameter_zone": True}]
            scheme = by_kind((await c.call("dimxpert", action="add", add=what))["annotations"])
            assert len(scheme) == 4
            for name, dimension, value in (("deeper", depth, 7), ("thicker", "D1@Boss-Extrude1", 12)):
                await c.call("configurations", action="add", name=name)
                await c.call("set_dimensions", values={dimension: value}, configurations=[name])
                await c.call("dimxpert", action="clear")
                if name == "deeper":
                    out = await c.call("dimxpert", action="import_scheme", configuration="Default")
                    assert (out["from"], out["into"]) == ("the part, configuration Default", "deeper") and by_kind(out["annotations"]) == scheme, out
                    assert "has a DimXpert scheme of its own" in await c.fails("dimxpert", action="import_scheme", configuration="Default")
                else:
                    says = await c.fails("dimxpert", action="import_scheme", configuration="Default")
                    assert re.search(r"^.*DistanceBetween\d+@Plane\d+\(10\): configuration thicker does not have the faces", says), says
            await c.call("configurations", action="activate", name="Default")
            assert by_kind((await c.call("dimxpert", action="list"))["annotations"]) == scheme
            await c.call("save_document", path="source.sldprt")
            await c.call("save_document", path="copy.sldprt")
            await c.call("dimxpert", action="clear")
            assert "has no DimXpert scheme" in await c.fails("dimxpert", action="import_scheme", configuration="thicker")
            out = await c.call("dimxpert", action="import_scheme", path="source.sldprt", configuration="Default")
            assert out["from"].lower() == "source.sldprt, configuration default" and by_kind(out["annotations"]) == scheme
            assert [Path(p).name.lower() for p in solidworks(lambda SW: [SW.cast(d, "IModelDoc2").GetPathName() for d in SW.app.GetDocuments()])] == ["copy.sldprt"]
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_dimxpert_gives_the_spacing_of_a_pattern(tmp_path: Path):
    """Holes at x 15 and 65, z -15 and -35: the pattern stands 15 from two sides, and its holes are 50 and 20 apart, on a mm
    and on an inch part. A tolerance set on the distance is on the dimensions of the spacing too, and what the table gives is
    what they show. The dimensions that repeat a location are not named as missing in it."""

    async def body(c: Session):
        await plate(c, HOLES)
        try:
            for units in ("mmgs", "ips"):
                await c.call("document_settings", units=units)
                made = (await c.call("dimxpert", datums=DATUMS, tolerance="plus_minus"))["annotations"]
                rows = {a["name"]: a for a in made if "spacing" in a}
                assert sorted(a["nominal"] for a in rows.values()) == pytest.approx([15, 15], abs=1e-3), made
                assert sorted(a["spacing"]["nominal"] for a in rows.values()) == pytest.approx([20, 50], abs=1e-3)
                assert all(a["spacing"]["plus"] > 0 > a["spacing"]["minus"] for a in rows.values())
                name = next(iter(rows))
                out = await c.call("dimxpert", action="set_tolerance", tolerances={name: {"plus": 0.4, "minus": 0.3}})
                now = next(a for a in out["annotations"] if a["name"] == name)
                assert (now["plus"], now["minus"]) == (now["spacing"]["plus"], now["spacing"]["minus"]) == (0.4, -0.3) and "same tolerance now" in out["note"], out
                listed = await c.call("dimxpert", action="export_list", path="pattern.csv", overwrite=True)
                spaced = [r for r in listed["rows"] if ", spacing in the direction of No. " in r["type"]]
                assert sorted(r["nominal"] for r in spaced) == pytest.approx([20, 50], abs=1e-3) and all(r["lower"] < r["nominal"] < r["upper"] for r in spaced)
                by_number = {r["No."]: r["feature"] for r in listed["rows"]}
                sides = {by_number[int(r["type"].rsplit(" ", 1)[1])] for r in spaced}
                assert len(sides) == 2 and all(re.fullmatch(r"\S.* to Hole Pattern\d+", s) for s in sides), sides  # from two different sides
                assert "without_limits" not in listed and "not_listed" not in listed, listed
                assert (now["spacing"]["nominal"] - 0.3, now["spacing"]["nominal"] + 0.4) in [(r["lower"], r["upper"]) for r in spaced], spaced
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_dimxpert_tolerances_on_blind_holes(tmp_path: Path):
    """A countersink 12 wide in a hole 12 deep, a counterbore 10 wide in one 10 deep, a tapped hole: each size takes a tolerance of
    its own and the others keep theirs, in the file too. Limits on one side of the size go in with their sign. Holes of two depths,
    which SolidWorks takes for one pattern, have no depth in the scheme that would be true for both."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Top")
            await c.call("sketch", entities=[{"type": "rectangle", "corner1": [0, 0], "corner2": [160, 60]}])
            await c.call("finish_sketch", fully_define=True)
            await c.call("extrude", depth=30)
            await c.call("hole", size="M5", kind="countersink", head_diameter=12, depth=12, positions=[[20, 30, -20]])
            await c.call("hole", size="M5", kind="counterbore", head_diameter=10, head_depth=4, depth=10, positions=[[50, 30, -40]])
            await c.call("hole", size="M6", kind="tapped", depth=15, positions=[[80, 30, -20]])
            await c.call("hole", size="Ø9", positions=[[110, 30, -40]])
            for x, z, depth in ((130, -20, 10), (145, -40, 16)):
                await c.call("hole", size="Ø8", depth=depth, positions=[[x, 30, z]])
            made = (await c.call("dimxpert", datums=["face@3,0,-3", "face@3,10,0", "face@0,10,-3"], tolerance="plus_minus"))["annotations"]
            want = {a["name"]: a for a in made}

            def named(kind, feature, nominal):
                return next(n for n, a in want.items() if a["kind"] == kind and feature in n and a["nominal"] == pytest.approx(nominal, abs=1e-3))

            sizes = [named("CounterSinkDiameter", "@CounterSink", 12), named("Depth", "@CounterSink", 12), named("CounterBore", "@CounterBore", 10),
                     named("Depth", "@CounterBore", 10), named("Depth", "@CounterBore", 4), next(n for n, a in want.items() if a["kind"] == "Depth" and "Simple Hole" in n)]
            bore = named("Diameter", "@Simple Hole", 9)
            asked = [(n, {"plus": round(0.05 * i, 2), "minus": 0.01 * i}, (round(0.05 * i, 2), -0.01 * i)) for i, n in enumerate(sizes, 1)]
            for name, spec, (plus, minus) in [*asked, (bore, {"upper": 0.028, "lower": 0.007}, (0.028, 0.007)), (bore, {"upper": -0.02, "lower": -0.041}, (-0.02, -0.041))]:
                out = await c.call("dimxpert", action="set_tolerance", tolerances={name: spec})
                want[name] = {**want[name], "plus": plus, "minus": minus}
                assert {a["name"]: a for a in out["annotations"]} == want
            assert "both limits on one side" in await c.fails("dimxpert", action="set_tolerance", tolerances={bore: {"plus": 0.03, "minus": 0.007}})
            uneven = next(a for a in made if a["kind"] == "Depth" and "Pattern" in a["name"])
            assert uneven["nominal"] is None and "plus" not in uneven and "not of one depth" in uneven["note"], uneven
            listed = await c.call("dimxpert", action="export_list", path="blind.csv")
            assert listed["without_values"] == [uneven["name"]] and "not_listed" not in listed, listed
            await c.call("save_document", path="blind.sldprt")
            await c.call("close_document")
            await c.call("open_document", path="blind.sldprt")
            assert {a["name"]: a for a in (await c.call("dimxpert", action="list"))["annotations"]} == want
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_dimxpert_pocket_and_blind_slot(tmp_path: Path):
    """The profile of a pocket has the tolerance of its frame, in the table for an inspection too. The width of a blind slot shows in
    no dimension that takes a tolerance; the radius that shows it is not named as missing in the table."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Top")
            await c.call("sketch", entities=[{"type": "rectangle", "corner1": [0, 0], "corner2": [120, 80]}])
            await c.call("finish_sketch", fully_define=True)
            await c.call("extrude", depth=20)
            for cut, depth in (({"type": "rounded_rectangle", "corner1": [20, 20, -30], "corner2": [50, 20, -50], "radius": 4}, 12),
                               ({"type": "slot", "start": [70, 20, -20], "end": [85, 20, -20], "width": 6}, 10)):
                await c.call("start_sketch", on="face@3,20,-3")
                await c.call("sketch", coords="model", entities=[cut])
                await c.call("finish_sketch")
                await c.call("extrude", cut=True, depth=depth)
            datums = ["face@3,0,-3", "face@3,10,0", "face@0,10,-3"]
            made = await c.call("dimxpert", datums=datums, values={"profile": 0.4})
            name, got = next((a["name"], a["tolerance"]) for a in made["annotations"] if "Profile" in a["name"] and "@Pocket" in a["name"])
            assert got == pytest.approx(0.4)
            await c.call("dimxpert", action="set_tolerance", tolerances={name: {"tolerance": 0.25}})
            listed = await c.call("dimxpert", action="export_list", path="pocket.csv")
            assert [r["upper"] for r in listed["rows"] if "Pocket" in r["feature"] and "profile" in r["type"]] == [0.25], listed
            made = (await c.call("dimxpert", datums=datums, tolerance="plus_minus"))["annotations"]
            width = next(a["name"] for a in made if a["kind"] == "Width" and a["nominal"] == pytest.approx(6))
            assert "has no dimension in the model" in await c.fails("dimxpert", action="set_tolerance", tolerances={width: {"plus": 0.1}})
            assert "not_listed" not in await c.call("dimxpert", action="export_list", path="slot.csv")
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_what_a_frame_covers(tmp_path: Path):
    """All around, all over, between two points, a projected zone and a composite are in SolidWorks' own frame, not only in the answer."""

    async def body(c: Session):
        await plate(c, HOLES)
        try:
            for label, face in zip("ABC", DATUMS):
                await c.call("add_datum", face=face, label=label)
            profile = {"face": "face@40,10,-25", "characteristic": "profile_surface", "tolerance": 0.2, "datums": ["A"]}
            await c.call("add_geometric_tolerance", **profile, applies_to="all_around")
            await c.call("add_geometric_tolerance", **profile, between=["x", "y"])
            hole = {"face": "face@18.3,5,-15", "characteristic": "position", "tolerance": 0.2, "datums": ["A", "B", "C"], "diameter_zone": True}
            await c.call("add_geometric_tolerance", **hole, projected_zone=12)
            await c.call("add_geometric_tolerance", **hole, material_condition="mmc", composite={"tolerance": 0.05, "datums": ["A"]})
            around, between, projected, composite = solidworks(covers)
            assert around["all around"] and around["bent"] and not between["all around"] and between["between"] == ["X", "Y"] and around["between"] is None
            assert projected["zone"] == (True, True, "12") and not projected["composite"] and composite["composite"]
            if solidworks(lambda SW: hasattr(SW._mod.IGtol, "SetAllOver")):
                await c.call("add_geometric_tolerance", **profile, applies_to="all_over")
                last = solidworks(covers)[-1]
                assert last["all over"] and last["bent"]
            else:
                assert "2026 SP2" in await c.fails("add_geometric_tolerance", **profile, applies_to="all_over")
                assert len(solidworks(covers)) == 4  # taken off again
            def values(SW):
                return [SW.cast(a.GetSpecificAnnotation(), "IGtol").GetFrameValues(1)[0] for a in SW.cast_all(SW.active().Extension.GetAnnotations(), "IAnnotation") if a.GetType() == SW.C.swGTol]

            there = solidworks(values)
            assert there == ["0.2"] * len(there) and "warning" not in await c.call("document_settings", decimals=3)
            changed = await c.call("document_settings", units="ips")
            assert f"The numbers of the {len(there)} feature control frames" in changed["warning"] and solidworks(values) == there  # 0.2 mm reads as 0.2 in now
            await c.call("add_geometric_tolerance", **hole, projected_zone=12.7)
            assert solidworks(covers)[-1]["zone"] == (True, True, ".5")
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_the_sheet_has_the_tolerance_that_was_set(tmp_path: Path):
    """0.015 is written out on a sheet with two decimals, or the answer says what stands there; in inches the size gets the
    decimals of its tolerance; block and general tolerances are listed as such."""

    async def body(c: Session):
        await plate(c, [(40, -25, 20)])
        await c.call("save_document", path="fine.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", isometric=False, scale="1:1")
            rows = {(r["name"], r["value"]): v["name"] for v in d["views"] for r in (await c.call("view_dimensions", view=v["name"]))["dimensions"]}
            (bore, _), view = next((k, v) for k, v in rows.items() if k[1] == pytest.approx(20))

            async def ask(**more):
                out = await c.call("view_dimensions", view=view, **more)
                return out, next(r for r in out["dimensions"] if r["name"] == bore)

            out, row = await ask(tolerance={bore: {"plus": 0.2}})
            assert "tolerance_decimals" not in out and "0.20" in row["text"] and "warning" not in row["tolerance"], row
            out, row = await ask(tolerance={bore: {"plus": 0.015}})
            assert out["tolerance_decimals"] == {bore: 3} and "0.015" in row["text"] and "20.00" in row["text"] and "warning" not in row["tolerance"], row
            out, row = await ask(tolerance={bore: {"plus": 0.015}}, decimals={bore: 2})
            assert "0.015" not in row["text"] and re.search(r"0\.015 reads 0\.0[12] mm: set decimals to 3", row["tolerance"]["warning"]), row
            out, row = await ask()  # it is said whenever the dimension is listed
            assert "set decimals to 3" in row["tolerance"]["warning"]
            out, row = await ask(tolerance={bore: {"type": "fit_with_tolerance", "hole": "H7"}}, decimals={bore: 3})
            assert "0.021" in row["text"] and "warning" not in row["tolerance"], row
            out, row = await ask(tolerance={bore: {"type": "limit", "plus": 0.0125, "minus": 0.02}})
            assert out["tolerance_decimals"] == {bore: 4} and "20.0125" in row["text"] and "19.98" in row["text"], row

            def give(kind):
                def set_type(SW):
                    from solidworks_mcp import tools_drawing as td
                    dim = next(dim for n, _, dim in td._view_dims(td._view(SW.drawing(SW.active()), view)) if n == bore)
                    SW.cast(dim.Tolerance, "IDimensionTolerance").Type = getattr(SW.C, kind)
                return set_type

            for kind, name in (("swTolBLOCK", "block"), ("swTolGeneral", "general")):
                solidworks(give(kind))
                row = (await ask())[1]
                assert row["tolerance"]["type"] == name and row["tolerance"].get("plus") != 0.0125, row  # not what the last one left behind
            await c.call("document_settings", units="ips")
            out, row = await ask(tolerance={bore: {"plus": 0.127}}, decimals={bore: 2})
            assert "0.005 reads" in row["tolerance"]["warning"], row
            out, row = await ask(tolerance={bore: {"plus": 0.0127}})
            assert out["tolerance_decimals"] == {bore: 4} and row["decimals"] == 4 and ".7874" in row["text"] and ".0005" in row["text"], row
        finally:
            await c.call("close_document", save=False)
            await c.call("close_document", name="fine.SLDPRT", save=False)

    run(tmp_path, body)


def test_tolerances_on_the_callout_of_a_hole(tmp_path: Path):
    """On a counterbore M5 a fine tolerance goes on the depth named and is written out, or the answer says how it reads; one
    that SolidWorks holds on the callout as a whole does not reach the sheet and is not listed."""

    async def body(c: Session):
        await plate(c, [(10, -10, 4)], h=20)
        await c.call("hole", kind="counterbore", size="M5", positions=[[50, 20, -25]])
        await c.call("save_document", path="bored.sldprt")
        try:
            d = await c.call("create_drawing", sheet="A3", isometric=False, scale="1:1")
            found = [(v["name"], r) for v in d["views"] for r in (await c.call("view_dimensions", view=v["name"]))["dimensions"] if r.get("sizes")]
            view, first = next((v, r) for v, r in found if any(s["name"].endswith("depth") for s in r["sizes"]))
            name, depth = first["name"], next(s["name"] for s in first["sizes"] if s["name"].endswith("depth"))

            def on_the_whole(SW):
                from solidworks_mcp import tools_drawing as td
                dim = next(dim for n, _, dim in td._view_dims(td._view(SW.drawing(SW.active()), view)) if n == name)
                tol = SW.cast(dim.Tolerance, "IDimensionTolerance")
                tol.Type = SW.C.swTolSYMMETRIC
                tol.SetValues(-0.0003, 0.0003)

            solidworks(on_the_whole)

            async def row(**more):
                out = await c.call("view_dimensions", view=view, **more)
                return out, next(r for r in out["dimensions"] if r["name"] == name)

            _, now = await row()
            assert "±" not in now["text"] and "tolerance" not in now and not any("tolerance" in s for s in now["sizes"]), now
            out, now = await row(tolerance={name: {"plus": 0.0125, "of": depth}})
            tol = next(s["tolerance"] for s in now["sizes"] if s["name"] == depth)
            assert (tol["type"], tol["plus"], tol["minus"]) == ("symmetric", 0.0125, 0.0125)
            assert "0.0125" in now["text"] and out["tolerance_decimals"] == {name: 4} and "warning" not in tol or "0.0125 reads" in tol["warning"], now
        finally:
            await c.call("close_document", save=False)
            await c.call("close_document", name="bored.SLDPRT", save=False)

    run(tmp_path, body)
