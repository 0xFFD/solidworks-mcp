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
            await c.call("modify_sketch", operations=[{"op": "construction", "items": [f"seg@{x},{y}"], "on": False}])
            both = {"op": "spline_tangent", "items": ["seg@50,30"], "at": [50, 30], "angle": 20}
            assert "at the two ends" in await c.fails("modify_sketch", operations=[{**both, "weight": 0.3}])
            # a weight SolidWorks cannot solve would leave a sketch whose spline goes with the next edit
            assert "put back as it was" in await c.fails("modify_sketch", operations=[{**both, "at": [0, 0], "weight": 1.5}])
            for angle in (20, -20):  # the second time it is a construction spline
                tan = await c.call("modify_sketch", operations=[{**both, "angle": angle}, *({**both, "at": at, "angle": angle, "weight": 0.3} for at in ([0, 0], [100, 0]))])
                assert [t["tangent_deg"] for t in tan["done"]] == pytest.approx([angle] * 3) and [t.get("weight") for t in tan["done"]] == [None, 0.3, 0.3]
                assert tan["status"] == "under_defined" and tan["segments"] == 1
                assert bool((await c.call("list_sketch"))["segments"][0].get("construction")) is (angle < 0)
                await c.call("modify_sketch", operations=[{"op": "construction", "items": ["seg@50,30"]}])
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


def test_check_finds_what_is_wrong_with_a_sketch(tmp_path):
    """The check names gaps and doubled lines where they are, and a sketch on a face counts its own regions only."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Top")
            await c.call("sketch", entities=[{"type": "polyline", "points": [[0, 0], [60, 0], [60, 40], [0, 40], [0, 0.02]]}, {"type": "circle", "center": [15, 20], "radius": 5}])
            done = await c.call("finish_sketch")
            ends = done["check"]["open_ends"]
            assert not done["check"]["usable_for_extrude"] and [(x["at"], x["nearest_end"], x["gap"]) for x in ends] == [([0, 0], [0, 0.02], 0.02), ([0, 0.02], [0, 0], 0.02)]
            await c.call("edit_sketch", sketch="Sketch1")
            await c.call("modify_sketch", operations=[{"op": "relation", "type": "merge", "items": ["pt@0,0", "pt@0,0.02"]}])
            good = (await c.call("list_sketch", check=True))["check"]
            assert good["usable_for_extrude"] and "problem" not in good and sorted((x["closed"], len(x["segments"])) for x in good["contours"]) == [(True, 1), (True, 4)]
            await c.call("sketch", entities=[{"type": "line", "from": [60, 0], "to": [60, 40]}])
            twice = (await c.call("list_sketch", check=True))["check"]
            assert not twice["usable_for_extrude"] and len(twice["duplicates"]) == 1 and len(twice["duplicates"][0]["segments"]) == 2
            await c.call("modify_sketch", operations=[{"op": "delete", "items": [f"seg:{max(twice['duplicates'][0]['segments'])}"]}])
            done = await c.call("finish_sketch")
            assert done["closed_regions"] == 2 and "check" not in done
            plate = (await c.call("extrude", depth=10))["volume_mm3"]
            assert plate == pytest.approx((2400 - math.pi * 25) * 10, rel=1e-3)

            for entities, regions in (([], 0), ([{"type": "rectangle", "corner1": [30, 10], "corner2": [50, 30]}, {"type": "circle", "center": [40, 20], "radius": 3}], 2)):
                await c.call("start_sketch", on="face@50,10,-35")  # the face has a hole of its own
                if entities:
                    await c.call("sketch", entities=entities)
                done = await c.call("finish_sketch")
                assert done["closed_regions"] == regions and ("hint" in done) == (not regions)
            assert (await c.call("extrude", depth=5))["volume_mm3"] == pytest.approx(plate + (400 - math.pi * 9) * 5)

            # a profile on both sides of its centerline cannot be revolved, which SolidWorks' own check does not say
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "circle", "center": [2, 60], "radius": 5}, {"type": "centerline", "from": [0, 50], "to": [0, 70]}])
            half = (await c.call("list_sketch", check=True))["check"]
            assert half["usable_for_extrude"] and not half["usable_for_revolve"] and "both sides of the centerline" in half["problem"]
            assert "feature_action" in await c.fails("modify_sketch", operations=[{"op": "delete", "items": ["feature:Boss-Extrude1"]}])  # not of this sketch

            # what a line cuts off an ellipse is trimmed away, and the half that is left closes with the line
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "ellipse", "center": [0, 120], "radius_x": 20, "radius_y": 10}, {"type": "line", "from": [-20, 120], "to": [20, 120]}])
            await c.call("modify_sketch", operations=[{"op": "trim", "at": [0, 110]}])
            left = await c.call("list_sketch", check=True)
            row = next(x for x in left["segments"] if x["type"] == "ellipse")
            assert {tuple(row["start"]), tuple(row["end"])} == {(20, 120), (-20, 120)} and left["check"]["usable_for_extrude"] and "problem" not in left["check"]
            assert (await c.call("finish_sketch"))["closed_regions"] == 1
            whole = (await c.call("mass_properties"))["volume_mm3"]
            assert (await c.call("extrude", depth=5, merge=False))["volume_mm3"] - whole == pytest.approx(math.pi * 20 * 10 / 2 * 5, rel=5e-4)  # SolidWorks measures ellipses no better
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_relations_are_listed_and_removed(tmp_path):
    """Relations and dimensions are listed with what they hold and deleted one by one; edits say which ones they cost."""

    async def body(c: Session):
        others = {8: b"", 3: b""}  # block files with a circle of this radius, made in another part
        await c.call("new_document", kind="part")
        await c.call("start_sketch", on="plane:Front")
        for r in others:
            await c.call("sketch", entities=[{"type": "circle", "center": [0, 10 * r], "radius": r}])
            await c.call("modify_sketch", operations=[{"op": "block", "items": [f"seg@{r},{10 * r}"], "base": [0, 10 * r], "save_as": f"{r}.sldblk"}])
            others[r] = (tmp_path / f"{r}.sldblk").read_bytes()
        await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            async def edit(*ops):
                return (await c.call("modify_sketch", operations=list(ops)))["done"]

            async def relations(which=True):
                return (await c.call("list_sketch", relations=which))["relations"]

            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "rectangle", "corner1": [0, 0], "corner2": [50, 30]}, {"type": "circle", "center": [20, 15], "radius": 4}])
            await edit({"op": "relation", "type": "coincident", "items": ["pt@0,0", "origin"]}, {"op": "dimension", "items": ["seg@25,0"], "value": 60}, {"op": "dimension", "items": ["seg@24,15"], "value": 9})
            rows = await relations()
            kinds = sorted(r["type"] for r in rows)
            assert kinds == ["coincident", "diameter", "distance", "horizontal", "horizontal", "vertical", "vertical"]
            assert [r["items"] for r in rows if r["type"] == "coincident"][0].count("origin") == 1
            assert {(r["dimension"], r["value"]) for r in rows if "dimension" in r} == {("D1@Sketch1", 60), ("D2@Sketch1", 9)}
            assert await relations("over_defining") == [] == await relations("dangling")

            s = await c.call("list_sketch", relations=True)
            assert {x["status"] for x in s["segments"]} == {"under_defined"} or "fully_defined" in {x["status"] for x in s["segments"]}
            top = next(x["i"] for x in s["segments"] if x["type"] == "line" and x["start"][1] == x["end"][1] == 30)
            assert await edit({"op": "delete_relation", "items": [f"seg:{top}"], "type": "horizontal"}) == [{"op": "delete_relation", "relations_deleted": ["horizontal"]}]
            assert await edit({"op": "delete", "items": ["dim:D2"]}) == [{"op": "delete", "dimensions_deleted": ["D2@Sketch1"]}]
            left = await relations()
            assert sorted(r["type"] for r in left) == ["coincident", "distance", "horizontal", "vertical", "vertical"]
            held = next(r["r"] for r in left if r["type"] == "coincident")
            assert await edit({"op": "delete", "items": [f"rel:{held}"]}) == [{"op": "delete", "relations_deleted": ["coincident"]}]
            assert "the sketch has 4 relations" in await c.fails("modify_sketch", operations=[{"op": "delete_relation", "items": ["rel:99"]}])
            assert (await c.call("list_sketch"))["segment_count"] == 5  # the geometry stays

            # a turned line is no longer horizontal, and the answer says so
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "line", "from": [0, 0], "to": [20, 0]}])
            await edit({"op": "relation", "type": "horizontal", "items": ["seg@10,0"]})
            assert (await edit({"op": "rotate", "items": ["seg@10,0"], "center": [0, 0], "angle": 30}))[0]["relations_removed"] == {"horizontal": 1}

            # a saved block is replaced only when asked
            await c.call("sketch", entities=[{"type": "circle", "center": [0, 60], "radius": 4}])
            block = {"op": "block", "items": ["seg@4,60"], "base": [0, 60], "save_as": "hole.sldblk"}
            await edit(block)
            saved = (tmp_path / "hole.sldblk").read_bytes()
            await c.call("sketch", entities=[{"type": "circle", "center": [0, 80], "radius": 6}])
            block |= {"items": ["seg@6,80"], "base": [0, 80]}
            assert "hole.sldblk" in await c.fails("modify_sketch", operations=[block])
            assert (tmp_path / "hole.sldblk").read_bytes() == saved
            await edit({**block, "overwrite": True})
            assert (tmp_path / "hole.sldblk").read_bytes() != saved

            # what is placed from a file is what the file holds: a block that this part saved there, whichever is in it now, or what the file brings
            place = {"op": "insert_block", "file": "hole.sldblk", "at": [200, 0]}
            volume = 0
            for i, (r, content) in enumerate(((6, None), (4, saved), (8, others[8]), (4, saved))):
                if content:
                    (tmp_path / "hole.sldblk").write_bytes(content)
                await c.call("start_sketch", on="plane:Front")
                assert await edit({**place, "at": [200 + 30 * i, 0]}) == [{"op": "insert_block", "block": "hole.sldblk"}]
                await c.call("finish_sketch")
                volume += math.pi * r**2 * 5
                assert (await c.call("extrude", depth=5))["volume_mm3"] == pytest.approx(volume)
            # by now SolidWorks has read the file, and reads no other version of it into this part
            (tmp_path / "hole.sldblk").write_bytes(others[3])
            await c.call("start_sketch", on="plane:Front")
            assert "hole.sldblk has changed since" in await c.fails("modify_sketch", operations=[place])

            # a relation that conflicts goes again, and nothing else does
            await c.call("sketch", entities=[{"type": "rectangle", "corner1": [0, 0], "corner2": [60, 40]}])
            await edit({"op": "dimension", "items": ["seg@30,0"], "value": 60}, {"op": "dimension", "items": ["seg@0,20"], "value": 40})
            rows = [{k: v for k, v in r.items() if k != "r"} for r in await relations()]
            assert sum("dimension" in r for r in rows) == 2
            err = await c.fails("modify_sketch", operations=[{"op": "relation", "type": "equal", "items": ["seg@30,0", "seg@0,20"]}])
            assert "The equal relation conflicts" in err and "and was not added." in err
            assert [{k: v for k, v in r.items() if k != "r"} for r in await relations()] == rows
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_airfoils_from_files_and_with_five_digits(tmp_path):
    """Published coordinates and 5-digit codes give the section they name; a trailing edge is as thick as asked."""
    k = 0.12 * 5  # NACA 0012 as a coordinate file, from its formula, with the trailing edge the formula has
    half = [((1 - math.cos(math.pi * i / 40)) / 2) for i in range(41)]
    y = [k * (0.2969 * x**0.5 - 0.1260 * x - 0.3516 * x**2 + 0.2843 * x**3 - 0.1015 * x**4) for x in half]
    rows = [*zip(reversed(half), reversed(y)), *zip(half[1:], [-v for v in y[1:]])]
    (tmp_path / "n0012.dat").write_text("NACA 0012 FROM FILE\n" + "\n".join(f"{a:.6f} {b:.6f}" for a, b in rows))
    area = 0.0815 * 100**2  # the usual figure for the area of a 12 % section of this family (0.0815 to 0.0825 chord^2)

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Front")
            made = (await c.call("sketch", entities=[{"type": "airfoil", "chord": 100, "origin": [0, 60 * i], **x} for i, x in enumerate((
                {"file": "n0012.dat"}, {"naca": "23012"}, {"naca": "0012", "te_thickness": 0}, {"naca": "2412", "te_thickness": 1}))]))["added"]
            assert made[0]["section"] == "NACA 0012 FROM FILE" and [m["max_thickness"] for m in made] == pytest.approx([12] * 4, abs=0.05)
            assert [m["te_thickness"] for m in made] == pytest.approx([0.252, 0.252, 0, 1], abs=0.003)
            assert [m["camber_pct"] for m in made] == pytest.approx([0, 1.84, 0, 2], abs=0.02)
            assert (made[1]["camber_at_pct"], made[3]["camber_at_pct"]) == (pytest.approx(15, abs=2), pytest.approx(40, abs=2))
            assert "none.dat" in await c.fails("sketch", entities=[{"type": "airfoil", "file": "none.dat", "chord": 100, "origin": [0, 0]}])
            assert (await c.call("finish_sketch"))["closed_regions"] == 4
            assert (await c.call("extrude", depth=1, merge=False))["volume_mm3"] == pytest.approx(4 * area, rel=0.02)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_mirror_images_stay_symmetric(tmp_path):
    """The mirror operation draws the image and ties it, so that a dimension on one side drives both."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            async def edit(*ops):
                return (await c.call("modify_sketch", operations=list(ops)))["done"]

            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "line", "from": [10, 5], "to": [30, 15]}, {"type": "circle", "center": [20, 30], "radius": 4}])
            out = (await edit({"op": "mirror", "items": ["seg@20,10", "seg@24,30"], "about": "y"}))[0]
            assert out["segments_added"] == 3 and out["symmetric_relations"] >= 2 and "y axis" in out["centerline"]  # a line, a circle and the centerline
            s = (await c.call("list_sketch"))["segments"]
            assert _circles(s) == {(20, 30), (-20, 30)} and _spans(s) >= {((10, 5), (30, 15)), ((-30, 15), (-10, 5))}
            await edit({"op": "dimension", "items": ["seg@24,30"], "value": 12})
            assert [x["radius"] for x in (await c.call("list_sketch"))["segments"] if x["type"] == "circle"] == [6, 6]
            again = (await edit({"op": "mirror", "items": ["seg@26,30", "seg@-26,30"], "about": "x"}))[0]
            assert again["segments_added"] == 3 and _circles((await c.call("list_sketch"))["segments"]) == {(x, y) for x in (20, -20) for y in (30, -30)}

            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "line", "from": [0, 0], "to": [40, 40]}, {"type": "arc", "center": [20, 0], "start": [25, 0], "end": [20, 5]},
                                             {"type": "arc", "center": [60, 0], "start": [65, 0], "end": [60, 5], "direction": "cw"}])
            s45 = {"op": "mirror", "items": [f"seg@{20 + 5 * 0.5**0.5},{5 * 0.5**0.5}"], "about": "seg@30,30"}
            assert (await edit(s45))[0]["segments_added"] == 1
            arc = next(x for x in (await c.call("list_sketch"))["segments"] if x["type"] == "arc" and x["center"] == [0, 20])
            assert {tuple(arc["start"]), tuple(arc["end"])} == {(0, 25), (5, 20)}
            # three quarters of a circle, drawn clockwise
            assert (await edit({**s45, "items": [f"seg@{60 - 5 * 0.5**0.5},{-5 * 0.5**0.5}"]}))[0]["segments_added"] == 1
            arc = next(x for x in (await c.call("list_sketch"))["segments"] if x["type"] == "arc" and x["center"] == [0, 60])
            a, b = (math.atan2(p[1] - 60, p[0]) for p in (arc["start"], arc["end"]))
            assert math.degrees((b - a if arc["direction"] == "ccw" else a - b) % (2 * math.pi)) == pytest.approx(270)
            assert "among the items" in await c.fails("modify_sketch", operations=[{**s45, "items": ["seg@30,30"]}])
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_slots_hexagons_and_curves_from_equations(tmp_path):
    """Volumes of what is drawn by overall length, on an arc, across flats and from formulas, against the ones by hand."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            async def area(*entities):
                await c.call("start_sketch", on="plane:Front")
                made = (await c.call("sketch", entities=list(entities)))["added"]
                assert (await c.call("finish_sketch"))["closed_regions"] == 1
                return (await c.call("extrude", depth=2, merge=False))["volume_mm3"] / 2, made

            total, _ = await area({"type": "slot", "start": [0, 0], "end": [30, 0], "width": 8, "length": "overall"})
            assert total == pytest.approx(22 * 8 + math.pi * 16)
            for x, want in (({"type": "slot", "center": [0, 40], "start": [20, 40], "end": [0, 60], "width": 6}, 60 * math.pi + math.pi * 9),
                            ({"type": "slot", "center": [100, 40], "start": [120, 40], "end": [100, 60], "width": 6, "direction": "cw"}, 180 * math.pi + math.pi * 9),
                            ({"type": "center_rectangle", "center": [60, 40], "size": [20, 10], "radius": 2}, 200 - (4 - math.pi) * 4),
                            ({"type": "polygon", "center": [60, 0], "sides": 6, "across_flats": 13}, 169 * math.sqrt(3) / 2)):
                now, made = await area(x)
                assert now - total == pytest.approx(want, rel=1e-5)
                total = now
            assert (made[0]["across_flats"], made[0]["across_corners"]) == (13, pytest.approx(15.0111, abs=1e-4))

            # a parabola with a chord over it, and an ellipse in two halves
            now, made = await area({"type": "equation", "y": "0.02*x*x - 100", "range": [-50, 50]}, {"type": "line", "from": [-50, -50], "to": [50, -50]})
            assert now - total == pytest.approx(100 * 50 * 2 / 3, rel=5e-5)
            assert (made[0]["start"], made[0]["end"]) == ([-50, -50], [50, -50]) and made[0]["length"] == pytest.approx(50 * 5**0.5 + 25 * math.asinh(2), abs=1e-3)
            total = now
            now, _ = await area(*({"type": "equation", "x": "10*cos(t)", "y": "5*sin(t) + 90", "t": t} for t in ([0, "pi"], ["pi", "2*pi"])))
            assert now - total == pytest.approx(50 * math.pi, rel=5e-5)

            await c.call("start_sketch", on="3d")
            coil = (await c.call("sketch", entities=[{"type": "equation", "x": "10*cos(t)", "y": "10*sin(t)", "z": "2*t", "t": [0, "4*pi"]}]))["added"][0]
            assert coil["length"] == pytest.approx(4 * math.pi * 104**0.5, abs=1e-3) and coil["end"] == pytest.approx([10, 0, 8 * math.pi], abs=1e-3)
            await c.call("finish_sketch")
            await c.call("start_sketch", on="plane:Front")
            for x, message in (({"x": "9*cos(t)", "y": "9*sin(t)", "t": [0, "2*pi"]}, "in two parts"), ({"y": "abs(x)", "range": [-5, 5]}, "must be smooth"), ({"y": "1/x", "range": [-5, 5]}, "no value at x = 0")):
                assert message in await c.fails("sketch", entities=[{"type": "equation", **x}])
            assert (await c.call("list_sketch"))["segment_count"] == 0
        finally:
            await c.call("close_document")

    run(tmp_path, body)
