"""Options of the tools that the other live tests leave alone, each against a value worked out by hand.
Run with: pytest -m integration tests/test_integration_options.py"""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run
from test_integration_features import block, outline, volume

pytestmark = pytest.mark.integration
needs_solidworks()

SQUARE = {"type": "rectangle", "center": [0, 0], "width": 40, "height": 40}


async def part(c: Session) -> None:
    """A new part in place of the one before."""
    await c.call("new_document", kind="part")


async def span(c: Session) -> tuple[list[float], list[float]]:
    b = await c.call("bounding_box")
    return b["min"], b["max"]


def test_sides_and_directions_of_features(tmp_path: Path):
    """The switches that turn a feature round do so, and change nothing else."""

    async def body(c: Session):
        await part(c)
        await outline(c, SQUARE)
        wide = 40 + 2 * 10 * math.tan(math.radians(5))
        grown = (await c.call("extrude", depth=10, draft=5, draft_outward=True))["volume_mm3"]
        assert grown == pytest.approx(10 / 3 * (1600 + wide**2 + 40 * wide), rel=1e-6)
        await c.call("close_document")

        side = 2 * math.tan(math.radians(30))  # the chamfer takes 2 mm off one face and this off the other
        for flip, off_the_top in ((False, side), (True, 2)):
            await part(c)
            await block(c, 40, 40, 20)
            cut = await c.call("chamfer", distance=2, angle=30, edges=["edge@20,20,0"], flip=flip)
            assert cut["volume_mm3"] == pytest.approx(32000 - side * 2 / 2 * 40, rel=1e-6)
            top = next(f for f in (await c.call("list_faces"))["faces"] if (f.get("normal") or [0, 0])[1] > 0.99)
            assert top["area_mm2"] == pytest.approx(1600 - off_the_top * 40, abs=1e-2)
            await c.call("close_document")

        for reverse, way in ((False, 1), (True, -1)):
            await part(c)
            await outline(c, {"type": "circle", "center": [0, 0], "radius": 50})
            await c.call("extrude", depth=10)
            await outline(c, {"type": "circle", "center": [40, 0], "radius": 3}, on="face@0,10,0")
            hole = (await c.call("extrude", cut=True, end="through_all"))["feature"]
            await c.call("circular_pattern", features=[hole], axis="face@50,5,0", count=3, angle=30, equal_spacing=False, reverse=reverse)
            at = sorted(f["axis_point"][2] for f in (await c.call("list_faces", type="cylinder"))["faces"] if f["hole"])
            assert at == pytest.approx(sorted(way * 40 * math.sin(math.radians(a)) for a in (0, 30, 60)), abs=1e-3)
            await c.call("close_document")

        quarter = math.pi * (20**2 - 10**2) * 5 / 4
        for how, z in (({}, (-20, 0)), ({"reverse": True}, (0, 20)), ({"midplane": True}, (-20 * math.sin(math.pi / 4), 20 * math.sin(math.pi / 4)))):
            await part(c)
            await outline(c, {"type": "rectangle", "corner1": [10, 0], "corner2": [20, 5]}, {"type": "centerline", "from": [0, 0], "to": [0, 5]}, on="plane:Front")
            assert (await c.call("revolve", angle=90, **how))["volume_mm3"] == pytest.approx(quarter, rel=1e-6)
            low, high = await span(c)
            assert (low[2], high[2]) == pytest.approx(z, abs=1e-3)
            await c.call("close_document")

        await part(c)
        await block(c, 40, 40, 20)
        await c.call("shell", thickness=2, remove_faces=["face@0,20,0"], outward=True)
        assert await volume(c) == pytest.approx(44 * 44 * 22 - 40 * 40 * 20, rel=1e-6)
        assert (await span(c))[0] == pytest.approx([-22, -2, -22], abs=1e-3)
        await c.call("close_document")

    run(tmp_path, body)


def test_ways_to_wind_a_helix(tmp_path: Path):
    """Direction, start, taper and spiral, by where the curve begins and ends (radius 10, pitch 5, 4 turns)."""

    async def body(c: Session):
        narrower = 20 * math.tan(math.radians(10))
        for how, start, end, hand in (
                ({}, [0, 0, 10], [0, 20, 10], "right"), ({"clockwise": True}, [0, 0, 10], [0, 20, 10], "left"),
                ({"reverse": True}, [0, 0, 10], [0, -20, 10], "left"), ({"start_angle": 90}, [10, 0, 0], [10, 20, 0], "right"),
                ({"taper_angle": 10}, [0, 0, 10], [0, 20, 10 - narrower], "right"),
                ({"taper_angle": 10, "taper_outward": True}, [0, 0, 10], [0, 20, 10 + narrower], "right"),
                ({"pitch": 3, "spiral": True}, [0, 0, 10], [0, 0, 22], None)):
            await part(c)
            await outline(c, {"type": "circle", "center": [0, 0], "radius": 10})
            h = await c.call("helix", **{"pitch": 5, "revolutions": 4, **how})
            assert h["start_point"] == pytest.approx(start, abs=1e-3) and h["end_point"] == pytest.approx(end, abs=1e-3), (how, h)
            assert h.get("hand") == hand, (how, h)
            await c.call("close_document")

    run(tmp_path, body)


def test_ribs_with_draft_and_to_one_side(tmp_path: Path):
    """A 30 by 30 triangle between two walls, 4 mm thick at the line, thicker towards the walls with draft."""

    async def body(c: Session):
        # draft leans both sides out by tan(3) times the distance from the line; over the triangle that distance averages
        # a third of its height (30 / sqrt 2)
        leaning = 450 * 2 * math.tan(math.radians(3)) * 30 / math.sqrt(2) / 3
        for how, extra in (({}, 0), ({"side": "one"}, 0), ({"side": "other"}, 0), ({"draft": 3}, leaning)):
            await part(c)
            await outline(c, {"type": "polyline", "points": [[0, 0], [60, 0], [60, 5], [5, 5], [5, 60], [0, 60]], "closed": True}, on="plane:Front")
            await c.call("extrude", depth=40, end="midplane")
            await outline(c, {"type": "line", "from": [5, 35], "to": [35, 5]}, on="plane:Front")
            assert (await c.call("rib", thickness=4, **how))["added_mm3"] == pytest.approx(1800 + extra, rel=1e-4), how
            await c.call("close_document")

    run(tmp_path, body)


async def sheet(c: Session) -> None:
    """A new blank of 100 x 40 x 2 with its top on the Top plane, bend radius 5, K-factor 0.4."""
    await part(c)
    await outline(c, {"type": "rectangle", "center": [0, 0], "width": 100, "height": 40})
    await c.call("sheet_metal_base", thickness=2, bend_radius=5, k_factor=0.4)


def test_where_a_sketched_bend_sits(tmp_path: Path):
    """The outer side of the wall by position, radius, side and bend value. The blank stays 100 long, so what one leg gains
    the other loses: the wall's end is at 2 x (radius + thickness) - allowance - (wall's outer side + 50) + 100 - thickness."""

    async def body(c: Session):
        length = lambda k, r=5.0, angle=90.0: math.radians(angle) * (r + k * 2)
        middle = 20 - length(0.4) / 2 + 7
        for how, outside, bend in (
                ({}, middle, length(0.4)), ({"position": "material_inside"}, 20, length(0.4)), ({"position": "material_outside"}, 22, length(0.4)),
                ({"position": "bend_outside"}, 27, length(0.4)), ({"reverse": True}, middle, length(0.4)),
                ({"radius": 3}, 20 - length(0.4, 3) / 2 + 5, length(0.4, 3)), ({"k_factor": 0.5}, 20 - length(0.5) / 2 + 7, length(0.5)),
                ({"bend_allowance": 9.0}, 22.5, 9), ({"bend_deduction": 4.0}, 22, 10)):
            await sheet(c)
            await outline(c, {"type": "line", "from": [20, -20], "to": [20, 20]}, on="face@0,0,0")
            made = await c.call("sketched_bend", fixed=[-30, 0, 0], **how)
            low, high = await span(c)
            turn = how.get("radius", 5) + 2
            up = 100 - (outside - turn + 50) - bend + turn - 2  # of the wall's end, from the top of the sheet
            y = (-2 - up, 0) if how.get("reverse") else (-2, up)
            assert (low[0], high[0]) == pytest.approx((-50, outside), abs=1e-3) and (low[1], high[1]) == pytest.approx(y, abs=1e-3), (how, low, high)
            assert "k_factor" not in made or how, made
            flat = await c.call("flat_pattern")
            assert flat["flat_size_mm"] == pytest.approx([100, 40], abs=1e-3) and flat["bends"] == 1
            await c.call("close_document")

        # a jog of two bends of 30 degrees: 6 of offset leave 2 (6 - 12 (1 - cos 30)) of slope between them
        for how, down in (({}, True), ({"reverse": True}, False)):
            await sheet(c)
            made = await c.call("jog", line=[[10, 0, -20], [10, 0, 20]], fixed=[-30, 0, 0], offset=6, **how)
            slope = 2 * (6 - 12 * (1 - math.cos(math.pi / 6)))
            low, high = await span(c)
            assert high[0] == pytest.approx(50 - 2 * length(0.4, angle=30) - slope + 6 + slope * math.cos(math.pi / 6), abs=1e-3), made
            assert (low[1], high[1]) == pytest.approx((-8, 0) if down else (-2, 6), abs=1e-3)
            await c.call("close_document")

    run(tmp_path, body)


def test_hems_of_every_kind_to_both_sides(tmp_path: Path):
    """A hem folds onto the side of the picked edge, with reverse onto the other one; outside puts it past the edge."""

    async def body(c: Session):
        for how, tall, past in (({"kind": "closed"}, 2.1, 0), ({"kind": "closed", "outside": True}, 2.1, 2.05), ({"kind": "open", "gap": 2}, 4, 0),
                                ({"kind": "teardrop", "radius": 2, "angle": 225}, 6, 0), ({"kind": "rolled", "radius": 3, "angle": 270}, 8, 0),
                                ({"kind": "rolled", "radius": 3, "angle": 270, "outside": True}, 8, 5)):
            for edge, reverse in (("edge@50,0,0", False), ("edge@50,0,0", True), ("edge@50,-2,0", False)):
                await sheet(c)
                await c.call("hem", edges=[edge], reverse=reverse, **how)
                low, high = await span(c)
                up = edge == "edge@50,0,0" and not reverse
                assert (low[1], high[1]) == pytest.approx((-2, tall) if up else (-2 - tall, 0), abs=1e-3), (how, edge, reverse)
                assert high[0] == pytest.approx(50 + past, abs=1e-3)
                await c.call("close_document")
        blanks = []
        for k in (0.4, 0.3, None):  # half a turn of the neutral line, pi (radius + k x 2) long
            await sheet(c)
            await c.call("hem", edges=["edge@50,0,0"], kind="closed", **({"k_factor": k} if k else {}))
            blanks.append((await c.call("flat_pattern"))["flat_size_mm"][0])
            await c.call("close_document")
        assert blanks[0] - blanks[1] == pytest.approx(math.pi * 0.1 * 2, abs=2e-3) and blanks[2] == pytest.approx(blanks[0], abs=1e-6)

    run(tmp_path, body)


def test_open_profiles_and_trays_become_sheet_metal(tmp_path: Path):
    """An open profile runs one way or half each way; a tray keeps its size, and what its corners lose is no fault."""

    async def body(c: Session):
        for how, z, blank in (({}, (0, 40), 47 + 27 + math.pi / 2 * (3 + 0.5 * 2)), ({"midplane": True}, (-20, 20), 47 + 27 + math.pi / 2 * 4),
                              ({"bend_allowance": 6.0}, (0, 40), 47 + 27 + 6), ({"bend_deduction": 3.0}, (0, 40), 52 + 32 - 3)):
            await part(c)
            await outline(c, {"type": "polyline", "points": [[0, 0], [50, 0], [50, 30]]}, on="plane:Front")
            await c.call("sheet_metal_base", thickness=2, bend_radius=3, depth=40, **how)
            low, high = await span(c)
            assert (low[2], high[2]) == pytest.approx(z, abs=1e-3) and sorted((await c.call("flat_pattern"))["flat_size_mm"]) == pytest.approx([40, blank], abs=2e-3)
            await c.call("close_document")

        for gap in (0.1, 0.8):
            await part(c)
            await block(c, 60, 40, 20)
            await c.call("shell", thickness=1.5, remove_faces=["face@0,20,0"])
            edges = ["edge@30,0,0", "edge@-30,0,0", "edge@0,0,20", "edge@0,0,-20"]
            made = await c.call("convert_to_sheet_metal", fixed_face="face@0,0,0", bend_edges=edges, thickness=1.5, bend_radius=2, gap=gap)
            assert made["bends"] == 4 and "warning" not in made, (gap, made)
            low, high = await span(c)
            assert low == pytest.approx([-30, 0, -20], abs=1e-3) and high == pytest.approx([30, 20, 20], abs=1e-3)
            walls = [f["area_mm2"] for f in (await c.call("list_faces"))["faces"] if f["type"] == "plane" and abs(f["normal"][1]) > 0.99 and f["area_mm2"] < 100]
            assert max(walls) == pytest.approx(1.5 * (60 - 2 * (1.5 + gap / math.sqrt(2))), abs=0.01), walls  # the walls stop short of the corner
            await c.call("close_document")

    run(tmp_path, body)


async def edited(c: Session, feature: str, **args) -> dict:
    return await c.call("edit_feature", feature=feature, **args)


def test_undo_says_what_went(tmp_path: Path):
    """In a part it goes back by features and names them; in a sketch and an assembly, where SolidWorks keeps no step, it says so."""

    async def body(c: Session):
        await part(c)
        await block(c, 40, 40, 10)
        made = (await c.call("fillet", radius=2, edges=["edge@20,10,0"]))["feature"]
        out = await c.call("undo")
        assert out["removed"] == [made] and "warning" not in out
        await c.call("set_dimensions", values={"D1@Boss-Extrude1": 15})
        assert "warning" not in await c.call("undo") and await volume(c) == pytest.approx(16000)
        await c.call("start_sketch", on="face@0,10,0")
        await c.call("sketch", entities=[{"type": "line", "from": [0, 0], "to": [5, 5]}])
        out = await c.call("undo")
        assert "removed" not in out and "modify_sketch" in out["warning"] and (await c.call("list_sketch"))["segment_count"] == 1
        await c.call("finish_sketch")
        await c.call("add_geometric_tolerance", face="face@0,10,0", characteristic="flatness", tolerance=0.1)
        out = await c.call("undo")
        assert len(out["removed"]) == 1 and "0.1" in out["removed"][0] and await volume(c) == pytest.approx(16000)
        await c.call("save_document", path="b.sldprt")
        await c.call("create_drawing", model="b.sldprt")
        await c.call("add_note", text="BREAK SHARP EDGES", position=[60, 60])
        assert "BREAK SHARP EDGES" in (await c.call("undo"))["removed"][0]
        await c.call("close_document", save=False)
        await c.call("close_document")
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="b.sldprt", positions=[[0, 0, 0], [80, 3, 0]])
            await c.call("add_mate", type="distance", refs=["plane:b-1/Top", "plane:b-2/Top"], distance=25)
            out = await c.call("undo")
            assert ("removed" in out) != ("warning" in out) and ("removed" in out) == ((await c.call("list_mates"))["count"] == 0)
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_what_a_hole_a_gusset_and_a_mirror_are_told(tmp_path: Path):
    """The thread that is left out, the place and side of a gusset, bodies mirrored and kept, a loft along a guide."""

    async def body(c: Session):
        for wanted in (True, False):
            await part(c)
            await block(c, 40, 40, 10)
            made = await c.call("hole", size="M6", kind="tapped", face="face@0,10,0", positions=[[0, 10, 0]], cosmetic_thread=wanted)
            assert made["cosmetic_thread"] is wanted and made["volume_mm3"] == pytest.approx(16000 - math.pi * 2.5**2 * 10, abs=0.01)
            await c.call("close_document")

        for at, side, z in (("start", "one_side", (-20, -16)), ("middle", "one_side", (0, 4)), ("middle", "centred", (-2, 2)),
                            ("middle", "other_side", (-4, 0)), ("end", "other_side", (16, 20))):
            await part(c)
            await outline(c, {"type": "polyline", "points": [[0, 0], [60, 0], [60, 5], [5, 5], [5, 60], [0, 60]], "closed": True}, on="plane:Front")
            await c.call("extrude", depth=40, end="midplane")
            await c.call("gusset", faces=["face@30,5,0", "face@5,30,0"], size=[20, 20], thickness=4, at=at, side=side)
            sides = [f["point"][2] for f in (await c.call("list_faces", type="plane"))["faces"] if abs(f["normal"][2]) > 0.99 and abs(f["area_mm2"] - 200) < 1]
            assert sorted(sides) == pytest.approx(z, abs=1e-3), (at, side)
            await c.call("close_document")

        await part(c)
        await block(c, 20, 20, 10)
        await outline(c, *({"type": "rectangle", "center": [x, 0], "width": w, "height": w} for x, w in ((50, 20), (100, 10))))
        await c.call("extrude", depth=5, merge=False)
        await c.call("mirror", plane="plane:Right", bodies=True, merge=False)
        assert (await c.call("list_bodies"))["count"] == 6 and await volume(c) == pytest.approx(2 * (4000 + 2000 + 500))
        await c.call("undo")
        small = next(b["name"] for b in (await c.call("list_bodies"))["bodies"] if b["volume_mm3"] == pytest.approx(500))
        await c.call("delete_body", bodies=[f"body:{small}"], keep=True)
        assert await volume(c) == pytest.approx(500)
        moved = await c.call("move_body", bodies=[f"body:{small}"], rotate=[0, 90, 0], center=[100, 0, 30])
        low, high = await span(c)  # from 30 behind the centre to 30 to its left, seen from above
        assert low == pytest.approx([65, 0, 25], abs=1e-3) and high == pytest.approx([75, 5, 35], abs=1e-3), moved
        await c.call("close_document")

    run(tmp_path, body)


def test_surfaces_knit_within_the_tolerance(tmp_path: Path):
    """0.05 mm apart is not joined at 0.0025 and is at 0.1; the ones that are not named stay as they are, and one that stands
    apart keeps the others from being joined."""

    async def body(c: Session):
        await part(c)
        for x in (0, 40, 80.05):
            sketch = await outline(c, {"type": "line", "from": [x, 0], "to": [x + 40, 0]}, on="plane:Front")
            await c.call("surface", kind="extrude", sketch=sketch, depth=20)
        assert "all of them or none" in await c.fails("knit_surfaces") and len((await c.call("list_bodies"))["surfaces"]) == 3
        assert (await c.call("knit_surfaces", tolerance=0.1))["surface_bodies"] == 1
        await c.call("close_document")
        await part(c)
        for x in (0, 40.05, 100):
            sketch = await outline(c, {"type": "line", "from": [x, 0], "to": [x + 40, 0]}, on="plane:Front")
            made = (await c.call("surface", kind="extrude", sketch=sketch, depth=20))["surfaces"]  # all there are by now
        assert len(set(made)) == 3
        pair = [f"body:{n}" for n in sorted(made)[:2]]
        assert "more than once" in await c.fails("knit_surfaces", bodies=[pair[0], pair[0]])
        assert "tolerance=0.1" in await c.fails("knit_surfaces", bodies=pair)
        assert len((await c.call("list_bodies"))["surfaces"]) == 3
        await c.call("knit_surfaces", bodies=pair, tolerance=0.1)
        assert sorted(b["faces"] for b in (await c.call("list_bodies"))["surfaces"]) == [1, 2]
        await c.call("close_document")
        # to the other side of a round bar; a surface of half a turn; a box without its lid
        for reverse in (False, True):
            await part(c)
            await outline(c, {"type": "circle", "center": [0, 0], "radius": 20})
            await c.call("extrude", depth=100)
            sketch = await outline(c, {"type": "line", "from": [-10, 50], "to": [10, 50]}, on="plane:Front")
            curve = await c.call("curve", kind="projected", sketch=sketch, faces=["face@0,50,20"], reverse=reverse)
            assert curve["start_mm"][2] == pytest.approx((-1 if reverse else 1) * math.sqrt(300), abs=1e-3) and curve["length_mm"] == pytest.approx(40 * math.asin(0.5), abs=1e-3)
            await c.call("close_document")
        await part(c)
        sketch = await outline(c, {"type": "line", "from": [10, 0], "to": [10, 20]}, on="plane:Front")
        axis = (await c.call("ref_axis", refs=["plane:Front", "plane:Right"]))["feature"]
        await c.call("surface", kind="revolve", sketch=sketch, axis=f"axis:{axis}", angle=180)
        assert (await c.call("list_bodies"))["surfaces"][0]["area_mm2"] == pytest.approx(math.pi * 10 * 20, rel=1e-5)
        await c.call("close_document")
        await part(c)
        await block(c, 40, 40, 10)
        await c.call("delete_faces", faces=["face@0,10,0"], patch=False)
        bodies = await c.call("list_bodies")
        assert bodies["count"] == 0 and [b["area_mm2"] for b in bodies["surfaces"]] == pytest.approx([1600 + 4 * 400])
        await c.call("close_document")

    run(tmp_path, body)


def test_a_replaced_part_can_still_move(tmp_path: Path):
    """Every instance is replaced at once, and what holds the new ones is told as it is; what touches or overlaps by request."""

    async def body(c: Session):
        await part(c)
        await block(c, 20, 20, 10)
        await c.call("save_document", path="cube.sldprt")
        await c.call("close_document")
        await part(c)
        await block(c, 20, 20, 10)
        await outline(c, {"type": "rectangle", "center": [5, 0], "width": 20, "height": 20})
        await c.call("extrude", depth=10, merge=False)
        await c.call("save_document", path="twins.sldprt")
        await c.call("close_document")
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="cube.sldprt", positions=[[0, 0, 0], [20, 0, 0]])
            assert [(await c.call("interference_check", coincident_as_interference=yes))["interferences"] for yes in (False, True)] == [0, 1]
            await c.call("insert_component", path="twins.sldprt", position=[0, 50, 0])
            assert (await c.call("interference_check"))["interferences"] == 0
            inside = (await c.call("interference_check", bodies_within_parts=True))["items"]
            assert [i["volume_mm3"] for i in inside] == pytest.approx([15 * 20 * 10])
            out = await c.call("edit_component", components=["cube-1"], action="replace", path="twins.sldprt", all_instances=True)
            assert sorted(r["origin_mm"][0] for r in out["components"]) == pytest.approx([0, 20]) and "warning" not in out
            rows = (await c.call("list_components"))["components"]
            assert len(rows) == 3 and all(r["file"].lower().endswith("twins.sldprt") and r["constrained"] == "under" for r in rows), rows
        finally:
            await c.call("close_document", save=False)
        # a configuration under another one, and a base flange that is made deeper to both sides
        await part(c)
        await outline(c, {"type": "polyline", "points": [[0, 0], [50, 0], [50, 30]]}, on="plane:Front")
        base = (await c.call("sheet_metal_base", thickness=2, bend_radius=3, depth=40, midplane=True))["feature"]
        assert (await edited(c, base, depth=60))["now"]["depth"] == pytest.approx(60)
        low, high = await span(c)
        assert (low[2], high[2]) == pytest.approx((-30, 30), abs=1e-3)
        out = await c.call("configurations", action="add", name="Child", parent="Default")
        assert out["configurations"] == [{"name": "Default"}, {"name": "Child", "parent": "Default"}]
        assert "Nobody" in await c.fails("configurations", action="add", name="X", parent="Nobody")
        assert "No material database 'nonsense'" in await c.fails("set_material", name="6061-T6 (SS)", database="nonsense")
        assert (await c.call("set_material", name="6061-T6 (SS)", database="solidworks materials"))["database"].lower() == "solidworks materials"
        await c.call("close_document", save=False)

    run(tmp_path, body)


def test_drawing_views_take_their_options(tmp_path: Path):
    """Tangent edges, break lines, the depth of a section and another sheet's scale are read back from the drawing."""

    async def body(c: Session):
        await part(c)
        await block(c, 80, 40, 20)
        await c.call("fillet", radius=5, edges=["edge@0,20,20"])
        await c.call("add_surface_finish", face="face@0,20,0", roughness="Ra 1.6", machining="prohibited", lay="circular")
        await c.call("add_datum", face="face@0,0,0", label="A")
        target = await c.call("add_datum_target", face="face@0,0,0", at=[20, 0, 5], label="A1", shape="circle", size=[8], far_side=True)
        assert target["far_side"] is True
        await c.call("save_document", path="opt.sldprt")
        drawing = await c.call("create_drawing", sheet="A3", scale="1:1", save_as="opt.slddrw")
        try:
            front = drawing["views"][0]["name"]
            for edges in ("phantom", "hidden", "visible"):
                assert (await c.call("edit_view", view=front, tangent_edges=edges))["tangent_edges"] == edges
            cut = await c.call("section_view", view=front, depth=15)
            assert cut["depth"] == pytest.approx(15) and cut["cut_faces"] == 1
            for style in ("zigzag", "small_zigzag", "straight", "curve", "jagged"):
                view = (await c.call("add_view", orientation="front", scale="1:2"))["view"]
                out = await c.call("broken_view", view=view, start=[-20, 10, 20], end=[20, 10, 20], style=style)
                wide = [box[2] - box[0] for box in (out["outline_before_mm"], out["outline_mm"])]
                assert wide[0] - wide[1] == pytest.approx(40 / 2 - 10, abs=0.1), style  # 40 mm less at 1:2, and the gap of 10
                await c.call("edit_view", view=view, delete=True)
            await c.call("sheets", action="add", name="Two", size="A4", scale="1:2")
            assert (await c.call("drawing_check", sheet="Two"))["sheets"] == ["Two"] and (await c.call("drawing_check", sheet="all"))["sheets"] == ["Sheet1", "Two"]
            await c.call("save_document")
        finally:
            await c.call("close_document", save=False)
        await c.call("open_document", path="opt.sldprt")
        assert "overwrite=true" in await c.fails("create_drawing", sheet="A4", save_as="opt.slddrw")
        assert (await c.call("create_drawing", sheet="A4", save_as="opt.slddrw", overwrite=True))["sheet_mm"] == [297, 210]
        await c.call("close_document", save=False)

    run(tmp_path, body)


def test_gaps_and_saw_cuts_of_a_frame(tmp_path: Path):
    """A post 2 mm short of its beam; bars of 600 with saw cuts of 3 and of 130 mm; a panel under pressure checked by hand."""

    async def body(c: Session):
        await part(c)
        await outline(c, {"type": "line", "from": [0, 0], "to": [300, 0]}, on="plane:Front")
        await c.call("structural_member", shape="square_tube", size=[40, 3])
        post = await outline(c, {"type": "line", "from": [150, 200], "to": [150, 40]}, on="plane:Front")
        await c.call("structural_member", shape="square_tube", size=[40, 3], sketch=post)
        out = await c.call("trim_members", members=["body:square_tube_40x3 (2)"], to=["body:square_tube_40x3 (1)"], corner="end", gap=2)
        assert sorted(i["length_mm"] for i in out["cut_list"]) == [178, 300]
        for kerf, bars, left in ((3, 1, [600 - 478 - 2 * 3]), (130, 2, [300 - 130, 422 - 130])):
            plan = (await c.call("cut_list", stock_length=600, kerf=kerf))["saw_plan"][0]
            assert plan["bars"] == bars and sorted(row["offcut_mm"] for row in plan["cutting"]) == pytest.approx(left), kerf
        await c.call("close_document")
        # a square simply supported plate: 0.2874 p b2 / t2 in the middle (Timoshenko, table 8, Poisson 0.3)
        panel = await c.call("plate_check", kind="pressure", thickness=3, size=[200, 200], pressure=0.01, yield_strength=250, e_modulus=200000, poisson=0.3)
        assert panel["max_stress_MPa"] == pytest.approx(0.2874 * 0.01 * 200**2 / 3**2, rel=2e-3) and panel["ok"] is True

    run(tmp_path, body)


def test_meshes_equations_and_lists_by_choice(tmp_path: Path):
    """A mesh as a solid, a surface or a picture only; an equation deleted; faces of one feature, edges of one face."""

    async def body(c: Session):
        await part(c)
        await block(c, 40, 40, 10)
        await outline(c, {"type": "circle", "center": [10, 0], "radius": 4}, on="face@0,10,0")
        cut = (await c.call("extrude", cut=True, end="through_all"))["feature"]
        assert [(f["type"], f["radius"]) for f in (await c.call("list_faces", feature=cut))["faces"]] == [("cylinder", 4)]
        assert (await c.call("list_edges", face="face@-15,10,15"))["count"] == 5
        assert len((await c.call("list_features"))["features"]) == len((await c.call("list_features", include_reference=False))["features"]) + 4  # planes and origin
        await c.call("equations", add=['"A" = 20', '"B" = "A" * 2'])
        assert [e["value"] for e in (await c.call("equations", delete=[1]))["equations"]] == [20]
        await c.call("export", path="m.stl")
        await c.call("close_document")
        for how, solids, sheets in (("solid", 1, 0), ("surface", 0, 1), ("graphics", 0, 0)):
            await c.call("import_file", path="m.stl", mesh_as=how)
            bodies = await c.call("list_bodies")
            assert (bodies["count"], len(bodies.get("surfaces", []))) == (solids, sheets), how
            await c.call("close_document")

    run(tmp_path, body)


def test_shapes_led_by_a_guide(tmp_path: Path):
    """A loft drawn in by its guide, a cut turned inside out, and embossed walls that keep one direction."""

    async def body(c: Session):
        square = lambda s: {"type": "rectangle", "center": [0, 0], "width": s, "height": s}
        plain = 50 / 3 * (1600 + 400 + 800)
        for bent in (False, True):
            await part(c)
            low = await outline(c, square(40))
            plane = (await c.call("ref_plane", mode="offset", refs=["plane:Top"], distance=50))["feature"]
            high = await outline(c, square(20), on=f"plane:{plane}")
            more = {}
            if bent:  # from the middle of one side to the middle of the other, hollow on the way
                more["guides"] = [await outline(c, {"type": "spline", "points": [[20, 0], [14, 25], [10, 50]]}, on="plane:Front")]
            made = (await c.call("loft", profiles=[low, high], **more))["volume_mm3"]
            assert 0.95 * plain < made < 0.999 * plain if bent else made == pytest.approx(plain, rel=1e-6)
            await c.call("close_document")
        await part(c)
        await block(c, 40, 40, 10)
        await outline(c, {"type": "circle", "center": [0, 0], "radius": 10}, on="face@0,10,0")
        cut = (await c.call("extrude", cut=True, end="through_all"))["feature"]
        assert (await edited(c, cut, flip_side_to_cut=True))["volume_mm3"] == pytest.approx(math.pi * 100 * 10, rel=1e-6)
        await c.call("close_document")
        # 12 x 10 wrapped on a bar of radius 20, 2 high: 0.6 rad of ring when the walls stand square to the bar; straight up, the
        # same width between two parallel walls
        under = lambda r, x: x * math.sqrt(r * r - x * x) + r * r * math.asin(x / r)
        half = 20 * math.sin(0.3)
        for how, extra in (({}, 0.6 * (22**2 - 20**2) / 2 * 10), ({"direction": "plane:Front"}, (under(22, half) - under(20, half)) * 10)):
            await part(c)
            await outline(c, {"type": "circle", "center": [0, 0], "radius": 20})
            bar = (await c.call("extrude", depth=40))["volume_mm3"]
            await outline(c, {"type": "rectangle", "center": [0, 20], "width": 12, "height": 10}, on="plane:Front")
            assert (await c.call("wrap", faces=["face@0,20,20"], kind="emboss", depth=2, **how))["volume_mm3"] - bar == pytest.approx(extra, rel=2e-3), how
            await c.call("close_document")

    run(tmp_path, body)
