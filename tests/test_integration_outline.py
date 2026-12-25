"""Outlines from DXF files against a real SolidWorks: areas and places compared with values worked out by hand."""

import math
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run
from test_outline import SLOT, area, block, document, entity, insert, line, ltype, poly, read, spline

pytestmark = pytest.mark.integration
needs_solidworks()


async def _thicker_by(c: Session, entity: dict, **more) -> tuple[float, dict]:
    """The area (mm2) an outline encloses, from a body 1 mm thick made of it, and what the sketch tool said about it."""
    await c.call("start_sketch", on="plane:Front")
    said = (await c.call("sketch", entities=[entity]))["added"][0]
    await c.call("finish_sketch")
    made = await c.call("extrude", depth=1, merge=False, **more)
    volume = made["volume_mm3"]
    await c.call("feature_action", features=[made["feature"]], action="delete")
    return volume, said


def test_dxf_outlines(tmp_path: Path):
    """What a DXF file draws comes out with the right size and area: arcs, circles, ellipses, splines, blocks, in mm and inches."""
    slot = [poly(SLOT, True, "CUT"), entity("CIRCLE", "CUT", g10=20, g20=0, g40=2)]
    (tmp_path / "slot.dxf").write_bytes(document(*slot, line(0, 0, 40, 0, "CUT", (6, "CENTER")), line(0, 9, 40, 9, "BEND"), entity("TEXT", "CUT", (1, "PN 1")), units=None))
    half = block("HALF", entity("ELLIPSE", g10=0, g20=0, g11=1, g21=0, g40=0.5, g41=0, g42=math.pi), line(-1, 0, 1, 0))
    (tmp_path / "half.dxf").write_bytes(document(insert("HALF", "0", (50, 30), x=3, y=1), units=1, blocks=[half]))
    # a Bezier curve over a line (its area by hand: 360), a curve with weights over another, a ring of a periodic spline
    ring = [(60 + 12 * math.cos(math.pi * k / 4), 8 * math.sin(math.pi * k / 4)) for k in range(8)]
    curves = [spline(3, [0] * 4 + [1] * 4, [(0, 0), (0, 20), (30, 20), (30, 0)]), line(0, 0, 30, 0),
              spline(2, [0] * 3 + [1] * 3, [(0, -30), (15, 0), (30, -30)], (1, 3, 1)), line(0, -30, 30, -30), spline(3, range(-3, 12), [*ring, *ring[:3]], flags=11)]
    (tmp_path / "curves.dxf").write_bytes(document(*curves))
    drawn = read(document(*curves)).curves
    want = [area(drawn[:2]), area(drawn[2:4]), area(drawn[4:])]
    assert want[0] == pytest.approx(360, rel=1e-5)

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            e = {"type": "dxf", "file": "slot.dxf"}
            await c.call("start_sketch", on="plane:Front")
            err = await c.fails("sketch", entities=[{"type": "circle", "center": [0, 0], "radius": 3}, e])
            assert "in mm the outline measures 50 x 14 mm, in inches 1270 x 355.6 mm" in err and "Nothing was added" in err
            assert "Its layers with something on them: CUT" in await c.fails("sketch", entities=[{**e, "units": "mm", "layers": ["OUTLINE"]}])
            assert (await c.call("list_sketch"))["segment_count"] == 0
            made = (await c.call("sketch", entities=[{**e, "units": "mm", "layers": ["CUT"], "at": [10, 20]}]))["added"][0]
            assert made["segments"] == 6 and made["dxf"] == {
                "file": "slot.dxf", "units": "mm (as asked)", "size": [50, 10], "entities": 3, "by_layer": {"CUT": 3}, "ignored": {"TEXT": 1}, "other_layers": {"BEND": 1},
                "line_types": {"CENTER": 1}, "notes": made["dxf"]["notes"], "box": [5, 15, 55, 25], "closed_outlines": 2}
            there = (await c.call("list_sketch"))["segments"]
            assert sorted((s["center"], s["radius"]) for s in there if s["type"] in ("arc", "circle")) == [([10, 20], 5), ([30, 20], 2), ([50, 20], 5)]
            assert [s["type"] for s in there if s.get("construction")] == ["line"]
            done = await c.call("finish_sketch")
            assert done["closed_regions"] == 2 and "check" not in done
            plate = await c.call("extrude", depth=2)
            assert plate["volume_mm3"] == pytest.approx(2 * (400 + 25 * math.pi - 4 * math.pi), abs=1e-2)
            await c.call("feature_action", features=[plate["feature"]], action="delete")

            # half an ellipse of 1 x 0.5 inch in a turned block; turned again and mirrored
            size, said = await _thicker_by(c, {"type": "dxf", "file": "half.dxf", "origin": "corner", "at": [40, 0], "angle": 40, "mirror": "left_right"})
            assert size == pytest.approx(2 * math.pi * 25.4 * 12.7 / 2, rel=1e-5) and said["segments"] == 4 and said["dxf"]["units"] == "inch"
            # B-splines by their own definition
            total, said = await _thicker_by(c, {"type": "dxf", "file": "curves.dxf", "origin": "center", "scale": 2})
            assert total == pytest.approx(4 * sum(want), rel=1e-5) and said["dxf"]["closed_outlines"] == 3
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_dxf_files_that_are_not_clean(tmp_path: Path):
    """A hole in very short sides, an oval in two halves that nearly meet, lines of another solid type, half an outline mirrored."""
    ring = [(20 + 0.5 * math.cos(math.radians(k)), 15 + 0.5 * math.sin(math.radians(k)), 0) for k in range(360)]
    plate = poly([(0, 0, 0), (50, 0, 0), (50, 30, 0), (0, 30, 0)], True, "0", (6, "SOLIDFONT"))
    centre = block("CENTRE", line(18, 15, 22, 15, "0", (6, "BYBLOCK")))
    (tmp_path / "plate.dxf").write_bytes(document(plate, poly(ring), insert("CENTRE", "0", (6, "AXIS")), blocks=[centre], layers=[ltype("SOLIDFONT"), ltype("AXIS", 2, -1)]))
    halves = [entity("ELLIPSE", g10=0, g20=0, g11=100, g21=0, g40=0.5, g41=a, g42=b) for a, b in ((0, 3.1416), (3.1416, 6.2832))]
    (tmp_path / "oval.dxf").write_bytes(document(*halves))
    (tmp_path / "half.dxf").write_bytes(document(line(0, 0, 20, 0), line(20, 0, 20, 10), line(20, 10, 0, 10)))

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            size, said = await _thicker_by(c, {"type": "dxf", "file": "plate.dxf"})
            assert size == pytest.approx(1500 - 90 * 0.25 * math.sin(math.radians(2)), abs=1e-3)  # 180 sides are left of the hole
            assert said["dxf"]["merged_short_sides"] == 360 and said["dxf"]["closed_outlines"] == 2 and said["dxf"]["line_types"] == {"AXIS": 1}
            size, said = await _thicker_by(c, {"type": "dxf", "file": "oval.dxf"})
            assert size == pytest.approx(math.pi * 5000, rel=1e-5) and said["dxf"]["closed_gaps"]["count"] == 1
            size, said = await _thicker_by(c, {"type": "dxf", "file": "half.dxf", "mirror": "left_right"})
            assert size == pytest.approx(400, abs=1e-3) and said["dxf"]["closed_outlines"] == 1 and said["dxf"]["box"] == [-20, 0, 20, 10]
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_thin_walls_on_ellipses(tmp_path: Path):
    """Walls 1 mm thick beside an ellipse of 40 x 20 mm, whose length is 96.8845 mm: outside they are longer by pi, inside shorter;
    beside a quarter of it with a line of 30 mm on from its top, by a quarter of that."""
    quarter = entity("ELLIPSE", g10=0, g20=0, g11=20, g21=0, g40=0.5, g41=0, g42=math.pi / 2)
    (tmp_path / "hook.dxf").write_bytes(document(quarter, line(0, 10, -30, 10)))

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            for shape, middle, turn in (({"type": "ellipse", "center": [0, 0], "radius_x": 20, "radius_y": 10}, 96.8845, math.pi), ({"type": "dxf", "file": "hook.dxf"}, 96.8845 / 4 + 30, math.pi / 4)):
                for side, sign in (("outside", 1), ("inside", -1)):
                    size, _ = await _thicker_by(c, shape, thin=1, thin_side=side)
                    assert size == pytest.approx(middle + sign * turn, abs=0.01), (shape["type"], side)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_flat_pattern_comes_back_as_an_outline(tmp_path: Path):
    """The DXF of a bent part's blank, read back: the same area; its bend line, on the same layer, does not disturb."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Top")
            await c.call("sketch", entities=[{"type": "rectangle", "corner1": [-40, -20], "corner2": [40, 20]}, {"type": "circle", "center": [10, 5], "radius": 6}])
            await c.call("finish_sketch")
            await c.call("sheet_metal_base", thickness=1.5, bend_radius=2)
            await c.call("edge_flange", edges=["edge@40,0,0"], length=15)
            await c.call("save_document", path="bracket.sldprt")
            blank = (await c.call("flat_pattern", export="blank.dxf"))["flat_size_mm"]
            await c.call("close_document")
            await c.call("new_document", kind="part")
            size, said = await _thicker_by(c, {"type": "dxf", "file": "blank.dxf", "origin": "center"})
            assert size == pytest.approx(math.prod(blank) - 36 * math.pi, rel=1e-5)
            assert sorted(said["dxf"]["size"]) == pytest.approx(sorted(blank), abs=1e-3) and said["dxf"]["line_types"] and said["dxf"]["units"] == "mm"
        finally:
            await c.call("close_document")

    run(tmp_path, body)
