"""Sketch tools against a real SolidWorks: what is drawn, moved, patterned and dimensioned is read back and compared."""

import math

import pytest
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()


def _spans(segments: list[dict]) -> set[tuple]:
    """Lines as unordered pairs of end points."""
    return {tuple(sorted((tuple(s["start"]), tuple(s["end"])))) for s in segments if s["type"] == "line"}


def test_rectangles_and_failed_calls(tmp_path):
    """Rectangles have the asked size, stay closed when driven, and a refused entity leaves nothing in the sketch."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Top")
            await c.call("sketch", entities=[{"type": "rectangle", "corner1": [50, 30], "corner2": [0, 0]},
                                             {"type": "center_rectangle", "center": [25, 15], "size": [20, 10]}])
            s = await c.call("list_sketch")
            assert s["segment_count"] == 8 and s["point_count"] == 8
            assert _spans(s["segments"]) == {
                ((0, 0), (50, 0)), ((50, 0), (50, 30)), ((0, 30), (50, 30)), ((0, 0), (0, 30)),
                ((15, 10), (35, 10)), ((35, 10), (35, 20)), ((15, 20), (35, 20)), ((15, 10), (15, 20))}
            err = await c.fails("sketch", entities=[{"type": "circle", "center": [5, 5], "radius": 2}, {"type": "slot", "start": [10, 5], "end": [20, 5], "width": 4},
                                                    {"type": "text", "at": [5, 20], "text": "A1", "height": 3},
                                                    {"type": "polyline", "points": [[40, 5], [45, 5], [45, 9]], "radius": 9}])
            assert "entities[3] (polyline)" in err and "Nothing was added" in err
            assert "off the sketch plane" in await c.fails("sketch", coords="model", entities=[{"type": "circle", "center": [5, 5, 0], "radius": 2}])
            again = await c.call("list_sketch")
            assert (again["segment_count"], again["point_count"]) == (8, 8)

            # the sides are held level and upright, so a driven width keeps the outline a closed rectangle
            out = await c.call("modify_sketch", operations=[
                {"op": "relation", "type": "coincident", "items": ["pt@0,0", "origin"]},
                {"op": "dimension", "items": ["seg@25,0"], "value": 60}, {"op": "dimension", "items": ["seg@0,15"], "value": 40},
                {"op": "dimension", "items": ["pt@0,0", "pt@15,10"], "orientation": "horizontal"}])
            assert [d.get("value") for d in out["done"][1:]] == [60, 40, 15]
            # a second width is refused before it does anything: SolidWorks would ask in a dialog, or over-define the sketch
            over = await c.fails("modify_sketch", operations=[{"op": "dimension", "items": ["seg@30,40"], "value": 55}])
            assert "already defined there (it measures 60 mm)" in over and "was not kept" in over
            extra = (await c.call("modify_sketch", operations=[{"op": "dimension", "items": ["seg@30,40"]}]))["done"][0]
            assert extra["driven"] and extra["value"] == 60
            assert _spans((await c.call("list_sketch"))["segments"]) >= {((0, 0), (60, 0)), ((60, 0), (60, 40)), ((0, 40), (60, 40)), ((0, 0), (0, 40))}
            assert (await c.call("finish_sketch", fully_define=True))["status"] == "fully_defined"
            assert (await c.call("extrude", depth=5))["volume_mm3"] == pytest.approx((60 * 40 - 200) * 5)

            # an arc whose end is rounded to a hundredth still closes the outline
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "arc", "center": [0, 0], "start": [10, 0], "end": [7.99, 6.02]}, {"type": "polyline", "points": [[7.99, 6.02], [0, 0], [10, 0]]}])
            assert (await c.call("finish_sketch"))["closed_regions"] == 1

            # construction reaches every shape, so none of these is part of the profile
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "rounded_rectangle", "corner1": [0, 0], "corner2": [60, 40], "radius": 5, "construction": True},
                                             {"type": "slot", "start": [5, 5], "end": [12, 5], "width": 4, "construction": True}])
            assert all(x.get("construction") for x in (await c.call("list_sketch"))["segments"])
            assert (await c.call("finish_sketch"))["closed_regions"] == 0
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def _circles(segments: list[dict]) -> set[tuple]:
    return {tuple(round(v, 2) + 0.0 for v in s["center"]) for s in segments if s["type"] == "circle"}


def test_mirrored_shapes_and_patterns(tmp_path):
    """Mirrored copies and sketch patterns lie where they should, whatever is mirrored or patterned."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "circle_grid", "origin": [10, 5], "count": [3, 2], "pitch": [8, 6], "diameter": 3, "mirror": "both"},
                                             {"type": "circle", "center": [0, 40], "radius": 2, "mirror": "both"}])
            grid = {(10 + 8 * i, 5 + 6 * j) for i in range(3) for j in range(2)}
            assert _circles((await c.call("list_sketch"))["segments"]) == {(a * x, b * y) for x, y in grid for a in (1, -1) for b in (1, -1)} | {(0, 40), (0, -40)}
            assert (await c.call("finish_sketch"))["closed_regions"] == 26  # none on top of another
            # a cambered section and its mirror image enclose the same area, above and below the axis
            areas = []
            for kw in ({}, {"mirror": "up_down"}):
                await c.call("start_sketch", on="plane:Front")
                await c.call("sketch", entities=[{"type": "airfoil", "naca": "4412", "chord": 100, "origin": [0, 20], "angle": 5, **kw}])
                await c.call("finish_sketch")
                areas.append((await c.call("extrude", depth=1, merge=False))["volume_mm3"])
            assert areas[1] - areas[0] == pytest.approx(2 * areas[0], rel=1e-4)

            # four lines about a centre; then a third of a circle, counterclockwise; then a row given by single numbers
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "rectangle", "corner1": [25, -2], "corner2": [35, 2]}])
            sides = ["seg@30,-2", "seg@30,2", "seg@25,0", "seg@35,0"]
            full = (await c.call("modify_sketch", operations=[{"op": "pattern", "items": sides, "center": [0, 0], "count": 4}]))["done"][0]
            assert full == {"op": "pattern", "segments_added": 12}
            assert _spans((await c.call("list_sketch"))["segments"]) >= {((-2, 25), (2, 25)), ((-2, 35), (2, 35)), ((-35, -2), (-35, 2)), ((-2, -35), (-2, -25))}
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "circle", "center": [20, 5], "radius": 2}])
            await c.call("modify_sketch", operations=[{"op": "pattern", "items": ["seg@22,5"], "center": [0, 0], "count": 3, "angle": 120},
                                                      {"op": "copy", "items": ["seg@22,5"], "by": [0, 30], "count": 2},
                                                      {"op": "rotate", "items": ["seg@22,5"], "center": [20, 0], "angle": -90, "copy": True},
                                                      {"op": "pattern", "items": ["seg@22,5"], "count": 3, "spacing": 10}])
            turned = [(20 * math.cos(a) - 5 * math.sin(a), 20 * math.sin(a) + 5 * math.cos(a)) for a in (math.pi / 3, 2 * math.pi / 3)]
            assert _circles((await c.call("list_sketch"))["segments"]) == {
                (20, 5), *((round(x, 2), round(y, 2)) for x, y in turned), (20, 35), (20, 65), (25, 0), (30, 5), (40, 5)}

            # what is held does not move, and the answer says so
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "line", "from": [0, 0], "to": [20, 0]}])
            err = await c.fails("modify_sketch", operations=[{"op": "relation", "type": "fixed", "items": ["seg@10,0"]}, {"op": "move", "items": ["seg@10,0"], "by": [0, 5], "keep_relations": True}])
            assert "operations[1] (move)" in err and "hold them" in err and "Already applied: [{'op': 'relation'}]" in err
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_relations_and_dimensions_on_points_and_angles(tmp_path):
    """Points are lined up and merged, angles are the ones drawn, corners are cut and rounded, and refused values leave nothing."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            async def edit(*ops):
                return (await c.call("modify_sketch", operations=list(ops)))["done"]

            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "line", "from": [0, 0], "to": [30, 0]}, {"type": "line", "from": [0, 0], "to": [15, 25.980762]}])
            ang = (await edit({"op": "dimension", "items": ["seg@20,0", "seg@7.5,12.990381"], "value": 50}))[0]
            assert (ang["was"], ang["value"], ang["unit"]) == (pytest.approx(60, abs=1e-4), 50, "deg")

            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "line", "from": [0, 0], "to": [30, -40]}, {"type": "circle", "center": [60, 10], "radius": 3},
                                             {"type": "circle", "center": [90, 17], "radius": 3}, {"type": "line", "from": [31, -41], "to": [60, -40]}])
            assert "above 0" in await c.fails("modify_sketch", operations=[{"op": "dimension", "items": ["seg@15,-20"], "value": 0}])
            far = await c.fails("modify_sketch", operations=[{"op": "dimension", "items": ["seg@15,-20"], "value": 1e9}])
            assert "it measures 50 mm" in far and "was not kept" in far
            done = await edit({"op": "dimension", "items": ["seg@15,-20"], "value": 50}, {"op": "relation", "type": "horizontal", "items": ["pt@60,10", "pt@90,17"]},
                              {"op": "relation", "type": "merge", "items": ["pt@30,-40", "pt@31,-41"]})
            assert done[0]["value"] == 50
            s = await c.call("list_sketch")
            level = [y for x, y in _circles(s["segments"])]
            assert level[0] == level[1] and s["point_count"] == 5
            assert {tuple(x["end"]) for x in s["segments"] if x["type"] == "line"} & {tuple(x["start"]) for x in s["segments"] if x["type"] == "line"}

            # corners: all four rounded at once, and one cut
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "rectangle", "corner1": [0, 0], "corner2": [50, 30]}])
            assert (await edit({"op": "fillet", "items": ["pt@0,0", "pt@50,0", "pt@50,30", "pt@0,30"], "radius": 3}))[0]["segments_added"] == 4
            await c.call("sketch", entities=[{"type": "polyline", "points": [[70, 0], [90, 0], [90, 20]]}])
            await edit({"op": "chamfer", "items": ["pt@90,0"], "distance": 4})
            assert ((86, 0), (90, 4)) in _spans((await c.call("list_sketch"))["segments"])
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_edits_in_a_3d_sketch(tmp_path):
    """Edits of a 3D sketch keep all three coordinates."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="3d")
            await c.call("sketch", entities=[{"type": "line", "from": [0, 0, 10], "to": [40, 0, 10]}])
            err = await c.fails("modify_sketch", operations=[{"op": "move", "items": ["seg:0"], "by": [0, 5]}])
            assert "by:[x, y, z] in model mm" in err
            out = await c.call("modify_sketch", operations=[
                {"op": "move", "items": ["seg:0"], "by": [0, 5, 20]}, {"op": "copy", "items": ["seg:0"], "by": [0, 0, 15]},
                {"op": "rotate", "items": ["seg@20,5,45"], "center": [0, 5, 45], "axis": [0, 1, 0], "angle": 90, "copy": True},
                {"op": "split", "at": [10, 5, 30]}])
            assert [d.get("segments_added") for d in out["done"]] == [None, 1, 1, 1]
            assert _spans((await c.call("list_sketch"))["segments"]) == {
                ((0, 5, 30), (10, 5, 30)), ((10, 5, 30), (40, 5, 30)), ((0, 5, 45), (40, 5, 45)), ((0, 5, 5), (0, 5, 45))}
            done = await c.call("finish_sketch", fully_define=True)
            assert "3D" in done["note"] and done["status"] == "under_defined"

            # points lined up along an axis, a corner bent, and the angle that is drawn (not the 120 degrees beside it)
            await c.call("start_sketch", on="3d")
            await c.call("sketch", entities=[{"type": "line", "from": [0, 0, 10], "to": [30, 0, 10]}, {"type": "line", "from": [0, 0, 10], "to": [15, 0, -15.980762]},
                                             {"type": "point", "at": [60, 5, 5]}, {"type": "point", "at": [80, 9, 7]}])
            out = (await c.call("modify_sketch", operations=[
                {"op": "relation", "type": "along_x", "items": ["pt@60,5,5", "pt@80,9,7"]},
                {"op": "dimension", "items": ["seg@15,0,10", "seg@7.5,0,-2.990381"]}, {"op": "fillet", "items": ["pt@0,0,10"], "radius": 4}]))["done"]
            assert out[1]["value"] == pytest.approx(60, abs=1e-4) and out[2]["segments_added"] == 1
            s = await c.call("list_sketch")
            a, b = [p["at"] for p in s["points"] if p["at"][0] >= 59]
            assert a[1:] == b[1:] and a[0] != b[0]
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_spline_picks_and_tangent_weights(tmp_path):
    """A spline is found by any point on it, and a tangent takes its weight."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Front")
            bow = {"type": "spline", "points": [[0, 0], [50, 30], [100, 0]]}
            await c.call("sketch", entities=[bow])
            x, y = (await c.call("modify_sketch", operations=[{"op": "spline_insert", "items": ["seg@50,30"], "at": [25, 21]}, {"op": "delete", "items": ["seg@50,30"]}]))["done"][0]["inserted"]
            assert y > 19  # between its fit points the curve is well above the chord: found there, and not on the chord
            await c.call("sketch", entities=[bow])
            assert "nearest one is" in await c.fails("modify_sketch", operations=[{"op": "construction", "items": ["seg@25,15"]}])
            await c.call("modify_sketch", operations=[{"op": "construction", "items": [f"seg@{x},{y}"]}])
            assert [s.get("construction") for s in (await c.call("list_sketch"))["segments"]] == [True]
            both = {"op": "spline_tangent", "items": ["seg@50,30"], "at": [50, 30], "angle": 20}
            assert "at the two ends" in await c.fails("modify_sketch", operations=[{**both, "weight": 0.3}])
            # a weight SolidWorks cannot solve would leave a sketch whose spline goes with the next edit
            assert "put back as it was" in await c.fails("modify_sketch", operations=[{**both, "at": [0, 0], "weight": 1.5}])
            tan = (await c.call("modify_sketch", operations=[both, *({**both, "at": at, "weight": 0.3} for at in ([0, 0], [100, 0]))]))
            assert [t["tangent_deg"] for t in tan["done"]] == pytest.approx([20] * 3) and [t.get("weight") for t in tan["done"]] == [None, 0.3, 0.3]
            assert tan["status"] == "under_defined" and tan["segments"] == 1
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_what_starting_and_finishing_a_sketch_report(tmp_path):
    """Only flat things take a sketch, and closing an edited sketch gives the new volume and the features it broke."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Top")
            await c.call("sketch", entities=[{"type": "rectangle", "corner1": [0, 0], "corner2": [50, 30]}, {"type": "circle", "center": [25, 15], "radius": 5}])
            await c.call("finish_sketch")
            await c.call("extrude", depth=10)
            assert "is a cylinder; a sketch needs a planar face" in await c.fails("start_sketch", on="face@30,5,-15")
            for on in ("feature:Boss-Extrude1", "feature:Sketch1", "edge@25,10,0"):
                assert "is not a plane or planar face" in await c.fails("start_sketch", on=on)
            await c.call("fillet", edges=["edge@0,5,0"], radius=3)
            area = 1500 - 9 * (1 - math.pi / 4)

            await c.call("edit_sketch", sketch="Sketch1")
            await c.call("modify_sketch", operations=[{"op": "move", "items": ["seg@30,15"], "by": [2, 0]}, {"op": "dimension", "items": ["seg@32,15"], "value": 12}])
            ok = await c.call("finish_sketch")
            assert "rebuild_errors" not in ok and ok["volume_mm3"] == pytest.approx((area - math.pi * 36) * 10)
            await c.call("edit_sketch", sketch="Sketch1")
            await c.call("modify_sketch", operations=[{"op": "delete", "items": ["seg@0,15"]}])
            await c.call("sketch", entities=[{"type": "polyline", "points": [[0, 30], [-5, 15], [0, 0]]}])
            broken = await c.call("finish_sketch")
            assert broken["closed_regions"] == 2 and list(broken["rebuild_errors"]) == ["Fillet1"]
        finally:
            await c.call("close_document")

    run(tmp_path, body)
