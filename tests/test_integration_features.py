"""Feature tools against a real SolidWorks: the numbers they give, and that a refused call leaves the model as it was.
Run with: pytest -m integration tests/test_integration_features.py"""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()


async def outline(c: Session, *entities: dict, on: str = "plane:Top", **args) -> str:
    """A finished sketch with the given entities; returns its name."""
    name = (await c.call("start_sketch", on=on))["sketch"]
    await c.call("sketch", entities=list(entities), **args)
    await c.call("finish_sketch")
    return name


async def block(c: Session, x: float, z: float, y: float, at: tuple[float, float] = (0, 0), **args) -> dict:
    """A block x by z on the Top plane, y high, centred at sketch point `at`."""
    await outline(c, {"type": "center_rectangle", "center": list(at), "size": [x, z]})
    return await c.call("extrude", depth=y, **args)


async def names(c: Session) -> list[str]:
    return [f["name"] for f in (await c.call("list_features"))["features"]]


async def bores(c: Session) -> list[float]:
    return sorted(f["radius"] for f in (await c.call("list_faces", type="cylinder"))["faces"] if f.get("hole"))


async def volume(c: Session) -> float:
    return (await c.call("mass_properties"))["volume_mm3"]


def test_extrude_depths_ends_and_drafts(tmp_path: Path):
    """Depths and ends that contradict each other are refused, and editing an end leaves no other end behind."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            sk = await outline(c, {"type": "center_rectangle", "center": [0, 0], "size": [40, 40]})
            assert "depth2 does not apply" in await c.fails("extrude", depth=10, end="midplane", depth2=5)
            inward = (await c.call("extrude", sketch=sk, depth=10, draft=5))["volume_mm3"]
            await c.call("undo")
            outward = (await c.call("extrude", sketch=sk, depth=10, draft=-5))["volume_mm3"]
            t = 10 * math.tan(math.radians(5))
            frustum = lambda b: 10 / 3 * (40**2 + b**2 + 40 * b)  # noqa: E731
            assert [inward, outward] == pytest.approx([frustum(40 - 2 * t), frustum(40 + 2 * t)], rel=1e-5)
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await block(c, 80, 50, 20, end="midplane")  # 10 each way from Top
            await outline(c, {"type": "circle", "center": [0, 0], "diameter": 10})
            hole = math.pi * 25
            cut = await c.call("extrude", cut=True, end="through_all_both")
            assert cut["volume_mm3"] == pytest.approx(80000 - 20 * hole)
            assert "give depth with end='blind'" in await c.fails("edit_feature", feature=cut["feature"], end="blind")
            out = await c.call("edit_feature", feature=cut["feature"], depth=3)  # through on both sides no longer
            assert set(out["changed"]) == {"end", "depth"} and out["volume_mm3"] == pytest.approx(80000 - 3 * hole)
            out = await c.call("edit_feature", feature=cut["feature"], depth2=4)
            assert out["volume_mm3"] == pytest.approx(80000 - 7 * hole)
            out = await c.call("edit_feature", feature=cut["feature"], end="blind", depth=5)
            assert "depth2=0" in out["note"] and out["volume_mm3"] == pytest.approx(80000 - 9 * hole)
            out = await c.call("edit_feature", feature=cut["feature"], end="midplane", depth=6)
            assert out["volume_mm3"] == pytest.approx(80000 - 6 * hole)
            assert "does not apply" in await c.fails("edit_feature", feature=cut["feature"], end="through_all", depth=5)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_planes_on_the_side_asked_for(tmp_path: Path):
    """A negative offset or angle is the other side, and the result says where the plane is."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            async def at(**args) -> tuple[str, float]:
                out = await c.call("ref_plane", mode="offset", refs=["plane:Top"], **args)
                return out["feature"], out["plane"]["origin_mm"][1]

            plane, y = await at(distance=20)
            assert y == pytest.approx(20)
            assert (await at(distance=-20))[1] == pytest.approx(-20)
            assert (await at(distance=20, flip=True))[1] == pytest.approx(-20)
            assert (await at(distance=-20, flip=True))[1] == pytest.approx(20)
            for d, want in ((-30, -30), (-35, -35), (5, -5)):  # a positive offset stays on the side the plane is on
                out = await c.call("edit_feature", feature=plane, distance=d)
                assert out["plane"]["origin_mm"][1] == pytest.approx(want), d
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_bodies_turned_and_shifted(tmp_path: Path):
    """A rotation and a translation in one call both happen, for a move and for a copy."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            name = (await block(c, 20, 10, 5))["feature"]
            boxes = lambda: c.call("list_bodies")  # noqa: E731
            out = await c.call("move_body", bodies=[f"body:{name}"], translate=[50, 0, 0], rotate=[0, 90, 0])
            assert len(out["features"]) == 2 and len(out["bodies"]) == 1
            box = await c.call("bounding_box")
            assert box["size"] == pytest.approx([10, 5, 20]) and box["min"] == pytest.approx([45, 0, -10])
            out = await c.call("move_body", bodies=[f"body:{out['bodies'][0]}"], translate=[0, 40, 0], rotate=[0, 90, 0], copy=True)
            assert len(out["bodies"]) == 2 and len((await boxes())["bodies"]) == 2
            box = await c.call("bounding_box")  # the original at x 45..55, the copy turned about the origin to z -55..-45 and 40 up
            assert box["min"] == pytest.approx([-10, 0, -55]) and box["max"] == pytest.approx([55, 45, 10])
            before = await names(c)
            assert "one call at a time" in await c.fails("move_body", bodies=[f"body:{out['bodies'][0]}"], translate=[0, 1, 0], rotate=[0, 9, 0], copy=True, count=3)
            assert await names(c) == before
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_mould_shrinkage_and_block_height(tmp_path: Path):
    """Shrinkage keeps a flat base on the parting plane, takes the named body of several, and a block too low is refused with nothing built."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            part = (await block(c, 60, 40, 20, at=(100, 0)))["volume_mm3"]
            other = (await block(c, 10, 10, 10, at=(200, 0), merge=False))["feature"]
            before = await names(c)
            msg = await c.fails("mould_split", parting_plane="plane:Top", part="body:Boss-Extrude1", above=20, shrinkage=2)
            assert "reaches 20.4 mm above" in msg
            assert await names(c) == before
            m = await c.call("mould_split", parting_plane="plane:Top", part="Boss-Extrude1", margin=20, above=30, below=30, shrinkage=2)
            scaled = part * 1.02**3
            plan = (61.2 + 40) * (40.8 + 40)
            assert m["core"]["volume_mm3"] == pytest.approx(plan * 30)  # the base stayed on the plane: no pocket in the core
            assert m["cavity"]["volume_mm3"] == pytest.approx(plan * 30 - scaled)
            left = {b["name"]: b for b in (await c.call("list_bodies"))["bodies"]}
            assert len(left) == 4 and other in left
            shrink = next(n for n in await names(c) if n.startswith("Scale"))
            out = await c.call("edit_feature", feature=shrink, scale=1.01)
            assert out["changed"] == ["scale"] and "broken_later" not in out
            now = [b["volume_mm3"] for b in (await c.call("list_bodies"))["bodies"]]
            for v in (part * 1.01**3, plan * 30 - part * 1.01**3):  # the part, and the cavity made with it
                assert min(abs(v - x) for x in now) < 0.1, now
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_refused_features_leave_nothing(tmp_path: Path):
    """Calls that fail after SolidWorks has made something take it out again, so the corrected call works."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await block(c, 80, 50, 10)
            await outline(c, {"type": "circle", "center": [-20, 10], "diameter": 6}, on="face@0,10,0")
            cut = (await c.call("extrude", cut=True, end="through_all"))["feature"]
            before, v = await names(c), await volume(c)
            corner = ["edge@40,10,0", "edge@0,10,25", "edge@40,5,25"]
            assert "not a corner" in await c.fails("fillet", radius=3, edges=corner, setback=[{"vertex": [40, 10, 24], "distance": 6}])
            assert "not on the sketch face" in await c.fails("driven_pattern", features=[cut], points=[[20, 10, 10], [0, 5, -10]])
            assert "Nothing named" in await c.fails("driven_pattern", features=["Cut-Extrude9"], points=[[20, 10, 10]])
            assert await names(c) == before and await volume(c) == pytest.approx(v)
            assert (await c.call("list_edges"))["edges"]  # no sketch was left open
            ends = [{"vertex": [40, 10, 25], "radius": 3}, {"vertex": [40, 10, -25], "radius": 2}]
            out = await c.call("fillet", kind="variable", edges=["edge@40,10,0"], vertex_radii=ends)
            assert out["volume_mm3"] < v
            v = out["volume_mm3"]
            pts = await outline(c, {"type": "point", "at": [20, 10]}, {"type": "point", "at": [20, -10]}, on="face@0,10,0")
            out = await c.call("driven_pattern", features=[cut], sketch=f"sketch:{pts}")
            assert out["volume_mm3"] == pytest.approx(v - 2 * math.pi * 9 * 10) and out["instances"] == 3
            # a chamfer larger than the block: the old one and what came after it stay
            chamfer = (await c.call("chamfer", distance=2, edges=["edge@-40,5,25"]))["feature"]
            await c.call("hole", size="M6", positions=[[0, 10, 0]])
            v, before = await volume(c), await names(c)
            assert "rejected" in await c.fails("edit_feature", feature=chamfer, distance=500)
            assert await volume(c) == pytest.approx(v) and await names(c) == before
            inside = (await c.call("ref_plane", mode="offset", refs=["plane:Top"], distance=5))["feature"]
            await outline(c, {"type": "center_rectangle", "center": [0, 20], "size": [5, 5]}, on=inside)
            skin = (await c.call("surface", kind="planar"))["surfaces"][0]
            before = await names(c)
            assert "added no material" in await c.fails("thicken", body=f"body:{skin}", thickness=2)
            assert await volume(c) == pytest.approx(v) and await names(c) == before
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_references_by_point_and_index(tmp_path: Path):
    """Profiles and paths by point, edges shared by two faces, and indices that survive the rollback of an edit."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await block(c, 80, 50, 10)
            shared = await c.call("chamfer", distance=1, faces=["face@0,10,0", "face@40,5,0"])
            assert shared["type"] == "Chamfer"
            assert not [e for e in (await c.call("list_edges", limit=100))["edges"] if e["type"] == "line" and e["mid"][:2] == pytest.approx([40, 10])]
            await c.call("undo")
            two = await c.call("chamfer", distance=2, distance2=5, edges=["edge@40,10,0"])
            assert two["volume_mm3"] == pytest.approx(40000 - 0.5 * 2 * 5 * 50)
            await c.call("undo")
            # an index given for an edit means the edge it means now, with a later hole in the model
            f = (await c.call("fillet", radius=2, edges=["edge@40,5,25"]))["feature"]
            await c.call("hole", size="Ø6.6", fastener="drill", positions=[[0, 10, 0]])
            v = await volume(c)
            edge = next(e for e in (await c.call("list_edges", limit=100))["edges"] if e["mid"] == pytest.approx([-40, 5, -25]))
            await c.call("edit_feature", feature=f, edges=[f"edge:{edge['i']}"])
            assert await volume(c) == pytest.approx(v)
            assert [e for e in (await c.call("list_edges", limit=100))["edges"] if e["mid"] == pytest.approx([40, 5, 25])]  # sharp again
            rim = next(e for e in (await c.call("list_edges", limit=100))["edges"] if e["type"] == "circle")
            assert "is not there yet" in await c.fails("edit_feature", feature=f, edges=[f"edge:{rim['i']}"])
            assert await volume(c) == pytest.approx(v)
            tube = await c.call("sweep", path="edge@0,10,25", circular_diameter=4)
            assert tube["volume_mm3"] - v == pytest.approx(0.75 * math.pi * 4 * 80, rel=1e-3)  # a quarter of it lies in the block
            plane = (await c.call("ref_plane", mode="offset", refs=["face@-40,5,0"], distance=30))["feature"]
            await outline(c, {"type": "center_rectangle", "center": [0, 5], "size": [50, 10]}, on=plane)
            v = await volume(c)
            out = await c.call("loft", profiles=["face@-40,5,0", (await names(c))[-1]])
            assert out["volume_mm3"] > v + 10000
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_helix_and_patterns_say_what_they_made(tmp_path: Path):
    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await block(c, 100, 60, 5)
            await outline(c, {"type": "circle", "center": [-40, 20], "diameter": 4}, on="face@0,5,0")
            cut = (await c.call("extrude", cut=True, end="through_all"))["feature"]
            args = {"features": [cut], "direction": "edge@0,5,30", "count": 4, "spacing": 20, "count2": 3, "spacing2": 15}
            assert "direction2" in await c.fails("linear_pattern", **args)
            out = await c.call("linear_pattern", **args, direction2="edge@50,5,0")
            assert "have 3:" in out["note"] and len(await bores(c)) == 4  # the edge runs the wrong way
            await c.call("feature_action", features=[out["feature"]], action="delete")
            out = await c.call("linear_pattern", **args, direction2="edge@50,5,0", reverse2=True)
            assert out["instances"] == 12 and "faces" not in out.get("note", "") and len(await bores(c)) == 12
            await c.call("feature_action", features=[out["feature"]], action="delete")
            one = await c.call("linear_pattern", features=[cut], direction="edge@0,5,30", count=2, spacing=10)
            assert "one direction only" in await c.fails("edit_feature", feature=one["feature"], count2=2)
            # x = -40 to 40 are on the block, 60 is not
            out = await c.call("edit_feature", feature=one["feature"], count=6, spacing=20)
            assert out["instances"] == 6 and "5 copies should have 5 faces and have 4" in out["note"] and len(await bores(c)) == 5
            await c.call("feature_action", features=[one["feature"]], action="delete")
            # round a corner of the block, 14 mm from the hole: of twelve, those at 15, 45 and 75 degrees are on it
            axis = (await c.call("ref_axis", refs=["edge@-50,2.5,-30"]))["feature"]
            out = await c.call("circular_pattern", features=[cut], axis=f"axis:{axis}", count=12)
            assert out["instances"] == 12 and "11 copies should have 11 faces and have 2" in out["note"] and len(await bores(c)) == 3
            await c.call("feature_action", features=[out["feature"]], action="delete")
            out = await c.call("driven_pattern", features=[cut], points=[[0, 5, 0], [20, 5, 0], [70, 5, 0]])
            assert out["instances"] == 4 and "3 copies should have 3 faces and have 2" in out["note"] and len(await bores(c)) == 3
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_copies_over_the_whole_length_of_a_curve(tmp_path: Path):
    """Without spacing the copies stand from end to end of the curve, on a closed one all round it."""

    async def body(c: Session):
        async def holes() -> list[tuple[float, float]]:
            return sorted((round(f["axis_point"][0], 2), round(-f["axis_point"][2], 2)) for f in (await c.call("list_faces", type="cylinder"))["faces"] if f.get("hole"))

        async def hole(x: float, y: float) -> str:
            await outline(c, {"type": "circle", "center": [x, y], "diameter": 4})
            return (await c.call("extrude", cut=True, end="through_all_both"))["feature"]

        await c.call("new_document", kind="part")
        try:
            await block(c, 100, 60, 5)
            sharp, line = [await outline(c, {"type": "polyline", "points": [[-40, 20], [40, 20], [40, -20]], **more}) for more in ({}, {"radius": 10})]
            cut = await hole(-40, 20)
            assert "without a corner" in await c.fails("driven_pattern", features=[cut], curve=f"sketch:{sharp}", count=4)
            out = await c.call("driven_pattern", features=[cut], curve=f"sketch:{line}", count=4)
            step = (70 + 5 * math.pi + 30) / 3
            assert out["instances"] == 4 and out["spacing"] == pytest.approx(step, abs=1e-3) and "note" not in out
            turn = (2 * step - 70) / 10  # the third one stands this far round the corner
            assert await holes() == [(-40, 20), (round(step - 40, 2), 20), (round(30 + 10 * math.sin(turn), 2), round(10 + 10 * math.cos(turn), 2)), (40, -20)]
            await edits(c, out["feature"], ({"spacing": 20}, 30000 - 4 * 20 * math.pi))
            before = await names(c)
            assert "hang for good" in await c.fails("driven_pattern", features=[cut], curve=f"sketch:{line}", count=2, spacing=5)
            assert "above 0" in await c.fails("driven_pattern", features=[cut], curve=f"sketch:{line}", count=2, spacing=0)
            assert await names(c) == before
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "circle", "center": [0, 0], "radius": 40})
            await c.call("extrude", depth=5)
            ring = await outline(c, {"type": "circle", "center": [0, 0], "radius": 20})
            out = await c.call("driven_pattern", features=[await hole(20, 0)], curve=f"sketch:{ring}", count=6)
            assert out["spacing"] == pytest.approx(40 * math.pi / 6, abs=1e-3) and "note" not in out
            assert await holes() == sorted((round(20 * math.cos(k * math.pi / 3), 2) + 0.0, round(20 * math.sin(k * math.pi / 3), 2) + 0.0) for k in range(6))
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_surfaces_trimmed_filled_and_knitted(tmp_path: Path):
    """A skin cut on its diagonal keeps the piece asked for, and a patch is knitted to its own skin only."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "center_rectangle", "center": [0, 0], "size": [80, 50]})
            skin = (await c.call("surface", kind="planar"))["surfaces"][0]
            await outline(c, {"type": "line", "from": [-48, -30], "to": [48, 30]})
            tool = next(n for n in (await c.call("surface", kind="extrude", depth=20))["surfaces"] if n != skin)
            for keep in ([-30, 0, -20], [30, 0, 20]):  # both pieces have the whole skin's box
                out = await c.call("trim_surface", target=f"body:{skin}", tool_body=f"body:{tool}", keep=keep)
                assert out["area_mm2"] == pytest.approx(2000)
                await c.call("feature_action", features=[out["feature"]], action="delete")
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            sk = await outline(c, {"type": "rectangle", "corner1": [0, 0], "corner2": [40, 30]})
            await c.call("surface", kind="extrude", sketch=sk, depth=20)
            await outline(c, {"type": "center_rectangle", "center": [200, 0], "size": [10, 10]})
            apart = (await c.call("surface", kind="planar"))["feature"]
            before = await names(c)
            assert "not joined" in await c.fails("knit_surfaces", form_solid=True)
            assert await names(c) == before
            cap = ["edge@20,20,0", "edge@40,20,-15", "edge@20,20,-30", "edge@0,20,-15"]
            out = await c.call("fill_surface", edges=cap, knit=True)
            assert out["knit"]["solid"] is False and out["knit"]["surface_bodies"] == 2  # the capped duct, and the one apart
            out = await c.call("fill_surface", edges=[e.replace(",20,", ",0,") for e in cap], knit=True)
            assert out["knit"]["solid"] is True and out["knit"]["volume_mm3"] == pytest.approx(24000)
            assert [s["name"] for s in (await c.call("list_bodies"))["surfaces"]] == [apart]
            assert "Call without knit" in await c.fails("fill_surface", edges=["edge@20,20,0"], knit=True)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_the_sketches_of_a_hole_go_by_their_own_names(tmp_path: Path):
    """They stand below the hole in the tree and not beside it: the name, dimensions and rebuild of the sketch before them were given for them."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Top")
            await c.call("sketch", entities=[{"type": "rectangle", "corner1": [-30, -20], "corner2": [30, 20]}])
            base = (await c.call("finish_sketch", fully_define=True))["sketch"]
            await c.call("extrude", depth=10)
            await c.call("hole", size="Ø6.0", positions=[[-20, 10, 0], [20, 10, 5]])
            assert f"@{base}" in str(await c.call("list_sketch", sketch=base, relations=True))
            for name in ("Sketch2", "Sketch3"):
                assert f"@{base}" not in str(await c.call("list_sketch", sketch=name, relations=True))
                await c.call("edit_sketch", sketch=name)
                assert (await c.call("finish_sketch"))["sketch"] == name
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_a_skin_of_several_faces_keeps_the_piece_pointed_at(tmp_path: Path):
    """SolidWorks sees only the first face of such a skin: it opens a message box, or keeps another piece, when a piece is picked elsewhere.
    So a piece without any of that face is kept by taking the others away, and one of several such pieces is refused."""

    async def body(c: Session):
        async def sheet(a, b, on="plane:Front", depth=20) -> str:
            before = {s["name"] for s in (await c.call("list_bodies")).get("surfaces", [])}
            await outline(c, {"type": "line", "from": a, "to": b}, on=on, coords="model")
            (new,) = set((await c.call("surface", kind="extrude", depth=depth))["surfaces"]) - before
            return new

        async def skin_of(*lines) -> str:
            await c.call("new_document", kind="part")
            for a, b in lines:
                await sheet([*a, 0], [*b, 0])
            await c.call("knit_surfaces", tolerance=0.1)
            (skin,) = [s["name"] for s in (await c.call("list_bodies"))["surfaces"]]
            return skin

        async def trimmed(skin, tool, keep, area):
            out = await c.call("trim_surface", target=f"body:{skin}", tool_body=f"body:{tool}", keep=keep)
            assert out["area_mm2"] == pytest.approx(area, abs=2) and "note" not in out, keep
            await c.call("feature_action", features=[out["feature"]], action="delete")

        skin = await skin_of(([0, 0], [40, 0]), ([40, 0.02], [80, 0.02]))
        try:
            side = (await c.call("ref_plane", mode="offset", refs=["plane:Right"], distance=15, flip=True))["feature"]
            tool = await sheet([-15, -15, 8], [-15, 15, 8], on=side, depth=120)
            for keep, area in (([20, 0, 4], 640), ([60, 0.02, 4], 640), ([20, 0, 15], 960), ([60, 0.02, 15], 960)):
                assert "on the cut itself" in await c.fails("trim_surface", target=f"body:{skin}", tool_body=f"body:{tool}", keep=[20, 0, 8])
                await trimmed(skin, tool, keep, area)  # right after one that was refused
            for x, ends in ((60, ([20, 0, 5], [70, 0.02, 5])), (20, ([60, 0.02, 5], [10, 0, 5]))):  # one of the short ends has none of the first face
                tool = await sheet([x, -15, 0], [x, 15, 0])
                for keep, area in zip(ends, (1200, 400)):
                    await trimmed(skin, tool, keep, area)
        finally:
            await c.call("close_document")
        for step in (0, 0.02):
            skin = await skin_of(([0, 0], [40, 0]), ([40 + step, 0], [40 + step, 30]), ([-step, 0], [-step, 30]))
            try:
                tool, refused = await sheet([-15, 12, 0], [55, 12, 0]), 0
                await trimmed(skin, tool, [20, 0, 5], 1280)
                for keep in ([-step, 20, 5], [40 + step, 20, 5]):
                    try:
                        await trimmed(skin, tool, keep, 360)
                    except AssertionError as why:  # the first face is the floor, which neither wall has any of
                        assert "Make the tool surface smaller" in str(why)
                        await trimmed(skin, await sheet([keep[0] - 15, 14, 0], [keep[0] + 15, 14, 0]), keep, 320)
                        refused += 1
                assert refused in (0, 2)  # SolidWorks puts the faces of a knit in any order
            finally:
                await c.call("close_document")

    run(tmp_path, body)


def test_a_window_cut_in_a_tube_keeps_the_piece_pointed_at(tmp_path: Path):
    """The window and the rest of a tube share all their edges, and SolidWorks kept one or the other unless told where to look; a tool that
    does not reach the skin makes it open a message box, so that is refused; and it lengthens a cut that ends inside the skin."""

    async def body(c: Session):
        async def skins(tool, depth, start=0):
            await c.call("new_document", kind="part")
            await outline(c, {"type": "circle", "center": [0, 0], "radius": 20}, on="plane:Top")
            tube = (await c.call("surface", kind="extrude", depth=50))["surfaces"][0]
            on = (await c.call("ref_plane", mode="offset", refs=["plane:Front"], distance=start, flip=True))["feature"] if start else "plane:Front"
            await outline(c, tool, on=on)
            return tube, next(n for n in (await c.call("surface", kind="extrude", depth=depth))["surfaces"] if n != tube)

        whole, pane = 2 * math.pi * 20 * 50, 4 * sum(20 * math.asin(math.sqrt(25 - y * y) / 20) for y in ((k + 0.5) / 400 for k in range(2000))) / 400
        drill = {"type": "circle", "center": [0, 25], "radius": 5}
        for reach, keep, area in (((30,), [-20, 10, 0], whole - pane), ((30,), [0, 25, 20], pane), ((80, 40), [-20, 10, 0], whole - 2 * pane), ((80, 40), [0, 25, 20], pane)):
            tube, tool = await skins(drill, *reach)
            try:
                out = await c.call("trim_surface", target=f"body:{tube}", tool_body=f"body:{tool}", keep=keep)
                assert out["area_mm2"] == pytest.approx(area, abs=0.1) and "note" not in out, (reach, keep, out)  # SolidWorks is 0.034 short for each window, 1 um along its edge
            finally:
                await c.call("close_document")
        tube, tool = await skins(drill, 10)
        try:
            before = await names(c)
            assert "does not cross" in await c.fails("trim_surface", target=f"body:{tube}", tool_body=f"body:{tool}", keep=[-20, 10, 0])
            assert await names(c) == before
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "center_rectangle", "center": [0, 25], "size": [60, 50]}, on="plane:Front")
            skin = (await c.call("surface", kind="planar"))["surfaces"][0]
            for down, told in ((20, True), (60, False)):  # the sheet goes 20 or all of the 50 down
                await outline(c, {"type": "line", "from": [0, -10], "to": [0, 10]}, on=(await c.call("ref_plane", mode="offset", refs=["plane:Top"], distance=52))["feature"])
                tool = next(n for n in (await c.call("surface", kind="extrude", depth=down, reverse=True))["surfaces"] if n != skin)
                out = await c.call("trim_surface", target=f"body:{skin}", tool_body=f"body:{tool}", keep=[-20, 40, 0])
                assert ("ends inside" in out.get("note", "")) is told, out
                assert out["area_mm2"] == pytest.approx(1500) or told
                await c.call("feature_action", features=[out["feature"]], action="delete")
                await c.call("delete_body", bodies=[f"body:{tool}"])
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_imported_holes_one_at_a_time(tmp_path: Path):
    """On an imported clevis one lug's hole is opened up, whole, then removed; the other lug's hole on the same axis stays."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        await block(c, 60, 40, 10)
        await outline(c, {"type": "rectangle", "corner1": [-30, -20], "corner2": [-20, 20]}, {"type": "rectangle", "corner1": [20, -20], "corner2": [30, 20]}, on="face@0,10,0")
        await c.call("extrude", depth=30)
        await outline(c, {"type": "circle", "center": [0, 25], "diameter": 10}, on="plane:Right")
        v = (await c.call("extrude", cut=True, end="through_all_both"))["volume_mm3"]
        await c.call("export", path="clevis.step", step_ap="214")
        await c.call("close_document")
        await c.call("import_file", path="clevis.step")
        try:
            assert "0 changes nothing" in await c.fails("move_faces", faces=["face@25,30,0"], distance=0)
            out = await c.call("move_faces", faces=["face@25,30,0"], distance=-0.5)
            assert out["volume_mm3"] == pytest.approx(v - math.pi * (5.5**2 - 25) * 10)
            assert set(await bores(c)) == {5.0, 5.5}
            gone = await c.call("delete_faces", faces=["face@25,30.5,0"])
            assert gone["volume_change_mm3"] == pytest.approx(math.pi * 5.5**2 * 10, rel=1e-6)
            assert set(await bores(c)) == {5.0}
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def drilled(diameter: float, depth: float) -> float:
    """What a drill takes away: the hole and its 118 degree tip."""
    r = diameter / 2
    return math.pi * r**2 * (depth + r / math.tan(math.radians(59)) / 3)


def test_hole_sizes_and_fits(tmp_path: Path):
    """A hole has the diameter asked for, when it is made and when its size is edited, or it is not made."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            v = (await block(c, 120, 60, 10))["volume_mm3"]
            before = await names(c)
            assert "offered" in await c.fails("hole", size="Ø5", fastener="tap_drill", positions=[[0, 10, 0]])  # it would drill Ø47
            assert "one diameter" in await c.fails("hole", size="Ø6.6", fit="loose", positions=[[0, 10, 0]])
            assert "tapped holes" in await c.fails("hole", size="M6", thread_depth=5, positions=[[0, 10, 0]])
            assert "rejected" in await c.fails("hole", size="M99", fit="loose", positions=[[0, 10, 0]])
            assert await names(c) == before
            for fit, depth, d in (("close", 6, 6.4), ("normal", 6, 6.6), ("loose", None, 7.0), ("close", None, 6.4)):
                out = await c.call("hole", size="M6", fit=fit, depth=depth, positions=[[0, 10, 0], [20, 10, 0]])
                assert out["diameter_mm"] == d and await bores(c) == [d / 2, d / 2]
                assert v - out["volume_mm3"] == pytest.approx(2 * (drilled(d, depth) if depth else math.pi * d**2 / 4 * 10), abs=0.01)
                await c.call("feature_action", features=[out["feature"]], action="delete")
                assert await names(c) == before
            assert (await c.call("hole", size="Ø6", standard="ansi_metric", positions=[[-50, 10, 0]]))["diameter_mm"] == 6
            out = await c.call("hole", size="Ø6.6", positions=[[0, 10, 0]])
            assert out["table"] == "iso/drill" and await bores(c) == [3, 3.3]
            out = await c.call("edit_feature", feature=out["feature"], size="Ø4")
            assert out["diameter_mm"] == 4 and await bores(c) == [2, 3]
            assert "no size" in await c.fails("edit_feature", feature=out["feature"], size="Ø99")
            assert await bores(c) == [2, 3]
            await c.call("feature_action", features=[out["feature"]], action="delete")
            for kind in ("counterbore", "simple"):  # the head's fit goes with it to the new size; a plain hole gets the normal one
                out = await c.call("hole", size="M6", kind=kind, fit="close", depth=8, positions=[[0, 10, 0]])
                assert out["diameter_mm"] == 6.4
                out = await c.call("edit_feature", feature=out["feature"], size="M8", depth=9.5)
                assert out["diameter_mm"] == (8.4 if kind == "counterbore" else 9) and out["diameter_mm"] / 2 in await bores(c)
                await c.call("feature_action", features=[out["feature"]], action="delete")
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_tapped_hole_depths(tmp_path: Path):
    """The hole and its thread have their own depths, when made and when edited."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            v = (await block(c, 60, 60, 30))["volume_mm3"]
            assert "deeper than the hole" in await c.fails("hole", size="M6", kind="tapped", depth=10, thread_depth=12, positions=[[0, 30, 0]])
            out = await c.call("hole", size="M6", kind="tapped", depth=15, thread_depth=12, positions=[[0, 30, 0]])
            assert v - out["volume_mm3"] == pytest.approx(drilled(5, 15), abs=0.01)
            out = await c.call("edit_feature", feature=out["feature"], depth=8)
            assert v - out["volume_mm3"] == pytest.approx(drilled(5, 8), abs=0.01) and "8 mm deep now" in out["note"]
            assert "deeper than the hole" in await c.fails("edit_feature", feature=out["feature"], thread_depth=9)
            out = await c.call("edit_feature", feature=out["feature"], thread_depth=5)
            assert out["changed"] == ["thread_depth"]
            out = await c.call("edit_feature", feature=out["feature"], depth=6)
            assert "note" not in out  # a 5 mm thread still fits
            out = await c.call("edit_feature", feature=out["feature"], size="M10")  # SolidWorks would make it as deep as the table has it
            assert v - out["volume_mm3"] == pytest.approx(drilled(8.5, 6), abs=0.01) and out["diameter_mm"] == 8.5
            out = await c.call("edit_feature", feature=out["feature"], size="M8", depth=20, thread_depth=16)
            assert v - out["volume_mm3"] == pytest.approx(drilled(6.8, 20), abs=0.01) and "note" not in out
            await c.call("feature_action", features=[out["feature"]], action="delete")
            out = await c.call("hole", size="M6", kind="tapped", thread_depth=12, positions=[[0, 30, 0]])
            assert v - out["volume_mm3"] == pytest.approx(math.pi * 2.5**2 * 30, abs=0.01)  # through, with 12 mm of thread
            out = await c.call("edit_feature", feature=out["feature"], depth=13)
            assert v - out["volume_mm3"] == pytest.approx(math.pi * 2.5**2 * 13, abs=0.01) and "flat bottom" in out["note"] and "thread" not in out["note"]
            plain = await c.call("hole", size="M6", positions=[[20, 30, 0]])
            assert "thread_depth does not apply" in await c.fails("edit_feature", feature=plain["feature"], thread_depth=5)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_holes_round_a_tube(tmp_path: Path):
    """The face of a tube can be named for several holes, and warnings of one of them reach the result."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "circle", "center": [0, 0], "radius": 20}, {"type": "circle", "center": [0, 0], "radius": 15}, on="plane:Front")
            await c.call("extrude", depth=100)
            before = await names(c)
            assert "not on the selected face" in await c.fails("hole", size="Ø6.6", face="face@20,0,50", positions=[[20, 0, 50], [0, 17, 100]])
            assert await names(c) == before
            for face in ("face@20,0,50", next(f"face:{f['i']}" for f in (await c.call("list_faces", type="cylinder"))["faces"] if f["radius"] == 20)):
                out = await c.call("hole", size="Ø6.6", face=face, depth=10, positions=[[20, 0, 50], [20, 0, 30]])
                assert len(out["features"]) == out["holes"] == 2 and out["diameter_mm"] == 6.6
                await c.call("feature_action", features=out["features"], action="delete")
            out = await c.call("hole", size="M5", kind="tapped", depth=5, positions=[[20, 0, 50], [0, 20, 50], [-20, 0, 50]])
            bad = {f["name"] for f in (await c.call("list_features"))["features"] if f["name"] in out["features"] and (f.get("rebuild") or f.get("error"))}
            assert set(out.get("rebuild", {})) >= bad and ("note" in out) == ("rebuild" in out)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_many_flat_patterns(tmp_path: Path):
    """A sheet metal part keeps a flat pattern per body at the end of its tree; the newest feature is before all of them."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            for i in range(4):
                await outline(c, {"type": "center_rectangle", "center": [100 * i, 0], "size": [60, 40]})
                await c.call("sheet_metal_base", thickness=2, bend_radius=2)
            out = await c.call("ref_plane", mode="offset", refs=["plane:Top"], distance=10)
            assert out["type"] == "RefPlane"
        finally:
            await c.call("close_document")

    run(tmp_path, body)


async def edits(c: Session, feature: str, *steps: tuple[dict, float]) -> None:
    """Each edit of the feature in turn, and the volume of the part after it."""
    for args, expected in steps:
        out = await c.call("edit_feature", feature=feature, **args)
        assert set(args) <= set(out["changed"]), args
        assert out["volume_mm3"] == pytest.approx(expected, rel=1e-5), args


def test_extrude_up_to_from_and_into(tmp_path: Path):
    """Ends at a plane or a skin, with an offset short of it or past it, a start beside the sketch, and chosen bodies."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            high = "plane:" + (await c.call("ref_plane", mode="offset", refs=["plane:Top"], distance=50))["feature"]
            low = "plane:" + (await c.call("ref_plane", mode="offset", refs=["plane:Top"], distance=-30))["feature"]
            await outline(c, {"type": "circle", "center": [0, 0], "diameter": 20})
            area = math.pi * 100
            boss = await c.call("extrude", up_to=high, offset=5, start_offset=10)
            assert boss["volume_mm3"] == pytest.approx(35 * area) and boss["solid_bodies"] == 1
            await edits(c, boss["feature"], ({"offset": -5}, 45 * area), ({"start_offset": 0}, 55 * area), ({"depth": 20}, 20 * area))
            box = await c.call("bounding_box")
            assert [box["min"][1], box["max"][1]] == pytest.approx([0, 20])
            assert "nothing to measure offset from" in await c.fails("edit_feature", feature=boss["feature"], offset=2)
            await edits(c, boss["feature"], ({"up_to": low}, 30 * area))
            for args in ({}, {"offset": 1}):
                assert "cannot be turned round" in await c.fails("edit_feature", feature=boss["feature"], reverse=False, **args)
            await edits(c, boss["feature"], ({"start_offset": 4, "offset": 1, "reverse": True}, 25 * area))
            box = await c.call("bounding_box")
            assert [box["min"][1], box["max"][1]] == pytest.approx([-29, -4])
            assert "the end would come before the start" in await c.fails("edit_feature", feature=boss["feature"], start_offset=29)
            await edits(c, boss["feature"], ({"up_to": high}, 46 * area), ({"depth": 12, "reverse": True}, 12 * area))  # turned round, the start with it
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            slab = (await block(c, 80, 50, 10))["feature"]
            await outline(c, {"type": "circle", "center": [0, 60], "diameter": 60}, on="plane:Front")
            bar = await c.call("extrude", depth=100, end="midplane", merge=False)
            assert bar["solid_bodies"] == 2
            top = "plane:" + (await c.call("ref_plane", mode="offset", refs=["plane:Top"], distance=100))["feature"]
            pocket = await outline(c, {"type": "center_rectangle", "center": [0, 0], "size": [20, 20]}, on=top)
            under = lambda r: 10 * math.sqrt(r**2 - 100) + r**2 * math.asin(10 / r)  # below a circle, 10 to either side  # noqa: E731
            out = await c.call("extrude", sketch=pocket, cut=True, up_to="face@0,90,0", offset=-5)  # a floor that follows the skin
            assert out["volume_mm3"] == pytest.approx(bar["volume_mm3"] - 20 * (under(30) - under(25)), abs=0.05)
            wide = await outline(c, {"type": "center_rectangle", "center": [0, 0], "size": [70, 20]}, on=top)
            before = await names(c)
            assert "does not cover the whole profile" in await c.fails("extrude", sketch=wide, cut=True, up_to="face@0,30,0")
            assert await names(c) == before
            hole = await c.call("extrude", sketch=pocket, cut=True, end="through_all", bodies=[f"body:{slab}"])
            assert hole["volume_mm3"] == pytest.approx(out["volume_mm3"] - 4000) and hole["solid_bodies"] == 2  # the bar over it is whole
            word = {"type": "text", "text": "PN 77", "height": 5}
            await outline(c, {**word, "at": [-8, -30]}, on=top)
            curved = await c.call("extrude", cut=True, up_to="face@0,90,30", offset=-0.3)
            await outline(c, {**word, "at": [15, -20]}, on="face@30,10,20")
            flat = await c.call("extrude", cut=True, depth=0.3)
            assert hole["volume_mm3"] - curved["volume_mm3"] == pytest.approx(curved["volume_mm3"] - flat["volume_mm3"], rel=0.02)  # as deep everywhere
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_thin_walls(tmp_path: Path):
    """Walls along closed and open outlines, on either side, with bends; thin cuts and thin revolves; and their thickness edited."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            for side, two, three in (("outside", 44 * 24 - 800, 46 * 26 - 800), ("inside", 800 - 36 * 16, 800 - 34 * 14), ("middle", 42 * 22 - 38 * 18, 43 * 23 - 37 * 17)):
                await outline(c, {"type": "center_rectangle", "center": [0, 0], "size": [40, 20]})
                tube = await c.call("extrude", depth=10, thin=2, thin_side=side)
                assert tube["volume_mm3"] == pytest.approx(10 * two), side
                await edits(c, tube["feature"], ({"thickness": 3}, 10 * three))
                await c.call("feature_action", features=[tube["feature"]], action="delete")
            await outline(c, {"type": "polyline", "points": [[0, 0], [30, 0], [30, 20]]})
            angle = await c.call("extrude", depth=10, thin=2, bend_radius=3)  # outside radius 5 at the corner
            assert angle["volume_mm3"] == pytest.approx(10 * (100 - (1 - math.pi / 4) * (25 - 9)), rel=1e-5)
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:  # up to a lid that the wall joins, drawn both ways: one of them comes out on the other side first and is made again
            await block(c, 80, 50, 10)
            lid = "plane:" + (await c.call("ref_plane", mode="offset", refs=["plane:Top"], distance=30))["feature"]
            await outline(c, {"type": "center_rectangle", "center": [0, 0], "size": [80, 50]}, on=lid)
            apart = (await c.call("extrude", depth=5, merge=False))["volume_mm3"]
            for points in ([[-20, -10], [20, -10], [20, 10]], [[20, 10], [20, -10], [-20, -10]]):
                await outline(c, {"type": "polyline", "points": points}, on="face@0,10,0")
                wall = await c.call("extrude", thin=2, thin_side="outside", up_to="face@0,30,0")
                assert wall["volume_mm3"] == pytest.approx(apart + 20 * (42 * 22 - 40 * 20)) and wall["solid_bodies"] == 1
                await c.call("feature_action", features=[wall["feature"]], action="delete")
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            slab = await block(c, 80, 50, 10)
            await outline(c, {"type": "circle", "center": [0, 0], "diameter": 20}, on="face@0,10,0")
            groove = await c.call("extrude", cut=True, depth=3, thin=2, thin_side="inside")
            left = 40000 - math.pi * (100 - 64) * 3
            assert groove["volume_mm3"] == pytest.approx(left)
            assert "not made with thin" in await c.fails("edit_feature", feature=slab["feature"], thickness=2)
            await outline(c, {"type": "centerline", "from": [100, 0], "to": [100, 30]}, {"type": "line", "from": [110, 0], "to": [110, 20]}, on="plane:Front")
            ring = await c.call("revolve", thin=2, thin_side="outside")
            assert ring["volume_mm3"] == pytest.approx(left + math.pi * (144 - 100) * 20) and ring["solid_bodies"] == 2
            await edits(c, ring["feature"], ({"thickness": 1}, left + math.pi * (121 - 100) * 20))
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_plane_modes(tmp_path: Path):
    """Square to a curve at its start, its end and along it, through three points, touching a cylinder, parallel through a point."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await block(c, 80, 50, 10)
            await outline(c, {"type": "circle", "center": [0, 100], "diameter": 30})
            await c.call("extrude", depth=40, merge=False)  # a post, its axis at z = -100
            path = "sketch:" + await outline(c, {"type": "polyline", "points": [[100, 0], [130, 40], [160, 40]]}, on="plane:Front")

            async def plane(mode: str, *refs: str, **args) -> tuple[list[float], list[float]]:
                p = (await c.call("ref_plane", mode=mode, refs=list(refs), **args))["plane"]
                return p["origin_mm"], p["normal"]

            def lies(p: tuple[list[float], list[float]], normal: list[float], *points: list[float]) -> bool:
                at, n = p
                along = sum(a * b for a, b in zip(n, normal)) / math.hypot(*normal)
                return abs(abs(along) - 1) < 1e-5 and all(abs(sum((q - o) * k for q, o, k in zip(pt, at, n))) < 1e-3 for pt in points)

            assert lies(await plane("normal_to_curve", path), [3, 4, 0], [100, 0, 0])
            assert lies(await plane("normal_to_curve", path, "vertex@160,40,0"), [1, 0, 0], [160, 40, 0])
            assert lies(await plane("normal_to_curve", "edge@0,10,25", distance=25), [1, 0, 0], [-15, 0, 0])
            assert "several pieces" in await c.fails("ref_plane", mode="normal_to_curve", refs=[path], distance=10)
            corners = [40, 10, 25], [-40, 10, 25], [-40, 0, -25]
            assert lies(await plane("three_points", *("vertex@" + ",".join(map(str, p)) for p in corners)), [0, 5, -1], *corners)
            assert lies(await plane("tangent", "face@15,20,-100", "plane:Right"), [1, 0, 0], [15, 0, 0])
            assert lies(await plane("tangent", "face@15,20,-100", "plane:Right", flip=True), [1, 0, 0], [-15, 0, 0])
            lean = [math.cos(math.radians(30)), 0, 0.5]  # and 15 from the axis, on the side of the picked point
            assert lies(await plane("tangent", "face@15,20,-100", "plane:Right", angle=30), lean, [15 * lean[0], 0, -100 + 15 * lean[2]])
            assert lies(await plane("parallel_at_point", "plane:Front", "vertex@40,10,25"), [0, 0, 1], [0, 0, 25])
            before = await names(c)
            assert "flat" in await c.fails("ref_plane", mode="parallel_at_point", refs=["edge@0,10,25", "vertex@40,10,25"])
            assert "500 mm along" in await c.fails("ref_plane", mode="normal_to_curve", refs=["edge@0,10,25"], distance=500)
            assert await names(c) == before
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_patterns_with_gaps_and_to_both_sides(tmp_path: Path):
    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "circle", "center": [0, 0], "diameter": 80})
            disc = (await c.call("extrude", depth=5))["volume_mm3"]
            await outline(c, {"type": "circle", "center": [30, 0], "diameter": 4}, on="face@0,5,0")
            cut = (await c.call("extrude", cut=True, end="through_all"))["feature"]

            async def turns() -> list[int]:
                holes = [f["axis_point"] for f in (await c.call("list_faces", type="cylinder"))["faces"] if f.get("hole")]
                return sorted(round(math.degrees(math.atan2(-z, x))) % 360 for x, _, z in holes)

            ring = await c.call("circular_pattern", features=[cut], axis="face@40,2.5,0", count=6, skip=[4])
            assert ring["instances"] == 5 and await turns() == [0, 60, 120, 240, 300]
            hole = math.pi * 4 * 5
            await edits(c, ring["feature"], ({"skip": [2, 6]}, disc - 4 * hole), ({"skip": []}, disc - 6 * hole))
            assert "seed itself" in await c.fails("edit_feature", feature=ring["feature"], skip=[1])
            await c.call("feature_action", features=[ring["feature"]], action="delete")
            assert "odd count" in await c.fails("circular_pattern", features=[cut], axis="face@40,2.5,0", count=4, angle=80, symmetric=True)
            fan = await c.call("circular_pattern", features=[cut], axis="face@40,2.5,0", count=5, angle=80, symmetric=True)
            assert fan["instances"] == 5 and await turns() == [0, 20, 40, 320, 340]
            assert (fan["angle_between"], fan["angle_total"]) == pytest.approx((20, 80))
            await edits(c, fan["feature"], ({"skip": [2]}, disc - 4 * hole))
            assert "own side only" in await c.fails("edit_feature", feature=fan["feature"], skip=[5])
            out = await c.call("edit_feature", feature=fan["feature"], count=3, angle=30, skip=[])
            assert out["instances"] == 3 and await turns() == [0, 15, 345]
            assert (out["angle_between"], out["angle_total"]) == pytest.approx((15, 30)) and "note" not in out
            assert "meet itself" in await c.fails("edit_feature", feature=fan["feature"], angle=360)
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            slab = (await block(c, 100, 60, 5))["volume_mm3"]
            await outline(c, {"type": "circle", "center": [-40, 20], "diameter": 4}, on="face@0,5,0")
            cut = (await c.call("extrude", cut=True, end="through_all"))["feature"]
            grid = await c.call("linear_pattern", features=[cut], direction="edge@0,5,30", count=4, spacing=20, direction2="edge@50,5,0", count2=3,
                                spacing2=15, reverse2=True, skip=[[2, 1], [3, 2]])
            hole = math.pi * 4 * 5
            assert grid["instances"] == 10 and grid["volume_mm3"] == pytest.approx(slab - 10 * hole)
            await edits(c, grid["feature"], ({"count2": 2}, slab - 6 * hole), ({"count2": 3, "skip": [[4, 3]]}, slab - 11 * hole), ({"skip": []}, slab - 12 * hole))
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_wrap_round_a_shaft(tmp_path: Path):
    """Engraved and raised outlines keep their length round the shaft; what misses the face or goes all the way round is refused."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "circle", "center": [0, 0], "diameter": 40})
            shaft = (await c.call("extrude", depth=60))["volume_mm3"]
            front = "plane:" + (await c.call("ref_plane", mode="offset", refs=["plane:Front"], distance=30))["feature"]
            patch = await outline(c, {"type": "center_rectangle", "center": [0, 30], "size": [20, 10]}, on=front)
            ring = lambda inner, outer: 10 * (20 / 20) * (outer**2 - inner**2) / 2  # 20 mm round a radius of 20 is one radian  # noqa: E731
            cut = await c.call("wrap", sketch=patch, faces=["face@0,30,20"], depth=0.5)
            assert cut["volume_mm3"] == pytest.approx(shaft - ring(19.5, 20))
            await edits(c, cut["feature"], ({"depth": 1}, shaft - ring(19, 20)))
            await outline(c, {"type": "center_rectangle", "center": [0, 45], "size": [20, 10]}, on=front)
            pad = await c.call("wrap", faces=["face@0,45,20"], kind="emboss", depth=0.5)
            assert pad["volume_mm3"] == pytest.approx(shaft - ring(19, 20) + ring(20, 20.5))
            low = await outline(c, {"type": "circle", "center": [0, 10], "diameter": 12}, on=front)
            line = await c.call("wrap", faces=["face@0,10,20"], kind="scribe")
            assert line["volume_mm3"] == pytest.approx(pad["volume_mm3"], rel=1e-5) and line["faces_added"] == 1  # its curves are fitted
            before = await names(c)
            assert "made nothing" in await c.fails("wrap", sketch=low, faces=["face@0,60,0"], depth=0.5)
            long = await outline(c, {"type": "text", "text": "SERIAL NUMBER 0123456789 ABCDEF", "at": [-70, 50], "height": 7}, on=front)
            assert "125.7 mm round" in await c.fails("wrap", faces=["face@0,55,20"], depth=0.5)  # above the pad
            assert await names(c) == [*before, long]
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "circle", "center": [0, 0], "diameter": 60})
            nose = (await c.call("extrude", depth=60, draft=10))["volume_mm3"]
            front = "plane:" + (await c.call("ref_plane", mode="offset", refs=["plane:Front"], distance=40))["feature"]
            await outline(c, {"type": "center_rectangle", "center": [0, 30], "size": [20, 10]}, on=front)
            r = 30 - 30 * math.tan(math.radians(10))
            cut = await c.call("wrap", faces=[f"face@0,30,{r}"], depth=0.5)
            bent = r / math.cos(math.radians(10))  # how the cone curves there
            assert cut["volume_mm3"] == pytest.approx(nose - 200 * 0.5 * (1 - 0.5 / (2 * bent)), abs=0.5)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_edits_of_helix_moves_fillets_and_chamfers(tmp_path: Path):
    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "circle", "center": [0, 0], "diameter": 20})
            spring = (await c.call("helix", pitch=5, revolutions=4))["feature"]
            for args, measures in (({"pitch": 6}, (6, 4, 24)), ({"height": 30}, (6, 5, 30)), ({"revolutions": 8, "height": 24}, (3, 8, 24)), ({"revolutions": 6}, (4, 6, 24))):
                out = await c.call("edit_feature", feature=spring, **args)
                assert (out["pitch"], out["revolutions"], out["height"]) == pytest.approx(measures)
                assert out["end_point"][1] == pytest.approx(measures[2])
            for turn, at in ((90, [10, 0, 0]), (0, out["start_point"])):  # and back to where it was
                assert (await c.call("edit_feature", feature=spring, start_angle=turn))["start_point"] == pytest.approx(at, abs=1e-3)
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            name = (await block(c, 20, 10, 5))["feature"]
            out = await c.call("move_body", bodies=[f"body:{name}"], translate=[50, 0, 0], rotate=[0, 90, 0])
            turn, shift = out["features"]
            await c.call("edit_feature", feature=turn, rotate=[0, 180, 0])
            await c.call("edit_feature", feature=shift, translate=[0, 0, 40])
            box = await c.call("bounding_box")
            assert box["min"] == pytest.approx([-10, 0, 35]) and box["max"] == pytest.approx([10, 5, 45])
            assert "only turns its bodies" in await c.fails("edit_feature", feature=turn, translate=[1, 0, 0])
            copies = (await c.call("move_body", bodies=[f"body:{out['bodies'][0]}"], translate=[30, 0, 0], copy=True))["feature"]
            await edits(c, copies, ({"count": 3}, 4000))
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await block(c, 80, 50, 10)
            bevel = (await c.call("chamfer", edges=["edge@-40,10,0"], distance=2))["feature"]
            await edits(c, bevel, ({"distance2": 3}, 40000 - 50 * 3), ({"angle": 30}, 40000 - 50 * 2 * math.tan(math.radians(30))), ({"distance": 1, "distance2": 1}, 40000 - 25))
            ends = [{"vertex": [40, 10, 25], "radius": 3}, {"vertex": [40, 10, -25], "radius": 2}]
            blend = (await c.call("fillet", kind="variable", edges=["edge@40,10,0"], vertex_radii=ends))["feature"]
            out = await c.call("edit_feature", feature=blend, vertex_radii=[{"vertex": [40, 10, 25], "radius": 2}])  # the same all along now
            assert out["volume_mm3"] == pytest.approx(40000 - 25 - 50 * 4 * (1 - math.pi / 4), rel=1e-5)
            assert sorted(v["radius"] for v in out["vertex_radii"]) == pytest.approx([2, 2])
            assert "has no vertex at" in await c.fails("edit_feature", feature=blend, vertex_radii=[{"vertex": [0, 10, 25], "radius": 2}])
            await outline(c, {"type": "centerline", "from": [0, 0], "to": [0, 30]}, {"type": "rectangle", "corner1": [0, 5], "corner2": [10, 30]}, on="plane:Front")
            knob = await c.call("revolve")
            assert knob["solid_bodies"] == 1
            await edits(c, knob["feature"], ({"merge": False}, out["volume_mm3"] + math.pi * 100 * 25))  # its own body: the overlap counts twice
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_an_edit_tells_what_it_broke_and_what_it_leaves_flat(tmp_path: Path):
    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            slab = (await block(c, 80, 50, 20))["feature"]
            hole = await c.call("hole", size="M6", kind="simple", positions=[[20, 20, 0]])
            out = await c.call("edit_feature", feature=hole["feature"], depth=8)
            assert "flat bottom" in out["note"]
            assert out["volume_mm3"] == pytest.approx(80000 - math.pi * hole["diameter_mm"] ** 2 / 4 * 8)
            await outline(c, {"type": "circle", "center": [0, 15], "diameter": 6}, on="face@0,10,25")
            side = (await c.call("extrude", cut=True, depth=5))["feature"]
            out = await c.call("edit_feature", feature=slab, depth=10)  # the side hole, 15 up, is in the air now
            assert list(out["broken_later"]) == [side] and "broken_later" in out["note"]
            assert "broken_later" not in await c.call("edit_feature", feature=slab, depth=9)  # it was broken before
            out = await c.call("edit_feature", feature=slab, depth=20)
            assert "broken_later" not in out
            for radius in (0, -2):
                assert "radius must be above 0" in await c.fails("edit_feature", feature=slab, radius=radius)
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await block(c, 80, 50, 10)
            edge = (await c.call("fillet", radius=2, edges=["edge@40,10,0"]))["feature"]
            assert "warning" not in await c.call("edit_feature", feature=edge, radius=3)
            assert "10.00 mm across" in (await c.call("edit_feature", feature=edge, radius=12))["warning"]
            blend = await c.call("fillet", radius=3, faces=["face@0,10,0"], faces2=["face@-40,5,0"])  # two face sets make it a face fillet
            sharp = 50 * (1 - math.pi / 4)
            assert (await c.call("edit_feature", feature=edge, radius=2))["volume_mm3"] == pytest.approx(40000 - sharp * (4 + 9), rel=1e-5), blend
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_edits_of_mirrors_patterns_and_bodies(tmp_path: Path):
    """Mirrors and patterns copy other features from now on, and thickened, offset and extruded surfaces change size."""

    async def body(c: Session):
        async def cut(x: float, y: float, r: float) -> str:
            await outline(c, {"type": "circle", "center": [x, y], "radius": r})
            return (await c.call("extrude", cut=True, end="through_all_both"))["feature"]

        await c.call("new_document", kind="part")
        try:
            await block(c, 80, 60, 10)
            h, v = 10 * math.pi, 48000.0  # what a hole of radius 1 takes away, and the plate
            three = await outline(c, *({"type": "point", "at": [x, 0]} for x in (0, 10, 20)))
            two = await outline(c, *({"type": "point", "at": [x, 5]} for x in (0, 10)))
            off = await outline(c, *({"type": "point", "at": [x, 0]} for x in (0, 10, 70)))
            big, small = await cut(-30, 20, 3), await cut(-30, -20, 2)
            mirrored = (await c.call("mirror", plane="plane:Right", features=[big]))["feature"]
            await edits(c, mirrored, ({"features": [big, small]}, v - 26 * h))
            tiny = await cut(-36, 0, 1)
            before = await names(c)
            assert f"{tiny} comes after {mirrored}" in await c.fails("edit_feature", feature=mirrored, features=[big, tiny])
            assert "copies features" in await c.fails("edit_feature", feature=mirrored, features=["body:Boss-Extrude1"])
            assert await names(c) == before and await volume(c) == pytest.approx(v - 27 * h)
            await edits(c, mirrored, ({"features": [small]}, v - 18 * h))
            row = (await c.call("linear_pattern", features=[tiny], direction="plane:Right", count=2, spacing=10))["feature"]
            await edits(c, row, ({"features": [tiny, small]}, v - 23 * h), ({"features": [tiny, small], "spacing": 7}, v - 23 * h))
            again = await c.call("edit_feature", feature=row, features=[small, tiny], count=2, spacing=7)
            assert "like that before" in again["note"] and again["instances"] == 2 and await volume(c) == pytest.approx(v - 23 * h)
            along = (await c.call("driven_pattern", features=[tiny], curve="edge@0,10,-30", count=3, spacing=13, reverse=True))["feature"]
            await edits(c, along, ({"count": 4}, v - 26 * h), ({"count": 2, "spacing": 12}, v - 24 * h), ({"features": [small]}, v - 27 * h))
            assert "missed the part" in (await c.call("edit_feature", feature=along, spacing=1000))["note"]
            await c.call("feature_action", features=[along], action="delete")
            at_points = (await c.call("driven_pattern", features=[tiny], sketch=f"sketch:{two}"))["feature"]
            assert (await c.call("edit_feature", feature=at_points, path=three))["instances"] == 4 and await volume(c) == pytest.approx(v - 26 * h)
            out = await c.call("edit_feature", feature=at_points, path=off)
            assert out["instances"] == 4 and "3 copies should have 3 faces and have 2" in out["note"] and await volume(c) == pytest.approx(v - 25 * h)
            await edits(c, at_points, ({"path": three}, v - 26 * h))
            await cut(35, 0, 1)  # the tree still takes features
            assert await volume(c) == pytest.approx(v - 27 * h)
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await block(c, 80, 60, 10)
            skin = await c.call("surface", kind="offset", faces=["face@-40,5,0"], distance=5)
            out = await c.call("edit_feature", feature=skin["feature"], distance=20)
            assert out["now"]["distance"] == 20
            thick = (await c.call("thicken", body=f"body:{skin['surfaces'][0]}", thickness=2, merge=False))["feature"]
            await edits(c, thick, ({"thickness": 3}, 48000 + 1800), ({"thickness": 3}, 48000 + 1800))
            assert "1.5" not in await c.fails("edit_feature", feature=thick, length=1.5)
            box = await c.call("bounding_box")
            assert abs(box["min"][0]) in (pytest.approx(60), pytest.approx(63))
            await outline(c, {"type": "line", "from": [100, 0], "to": [130, 0]}, on="plane:Front")
            sheet = (await c.call("surface", kind="extrude", depth=10))["feature"]
            out = await c.call("edit_feature", feature=sheet, depth=20, reverse=True)
            assert out["now"]["depth"] == 20 and out["now"]["reverse"] is True
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_edits_of_combined_bodies_and_moved_faces(tmp_path: Path):
    """A combine feature does another operation with the same bodies, and a moved face goes another distance or the other way."""

    async def body(c: Session):
        disc = 25 * math.pi  # mm2; it stands 10 mm in the plate and 10 mm above it
        for main in (0, 1):
            await c.call("new_document", kind="part")
            try:
                await block(c, 80, 60, 10)
                await outline(c, {"type": "circle", "center": [25, -20], "radius": 5})
                await c.call("extrude", depth=20, merge=False)
                bodies = [b["name"] for b in sorted((await c.call("list_bodies"))["bodies"], key=lambda b: -b["volume_mm3"])]
                made = await c.call("combine", operation="add", main=bodies[main], tools=[bodies[1 - main]])
                assert made["volume_mm3"] == pytest.approx(48000 + 10 * disc)
                left = [48000 - 10 * disc, 10 * disc][main]
                out = await c.call("edit_feature", feature=made["feature"], operation="subtract")
                assert out["volume_mm3"] == pytest.approx(left) and f"cut out of {bodies[main]}" in out["note"]
                await edits(c, made["feature"], ({"operation": "common"}, 10 * disc), ({"operation": "add"}, 48000 + 10 * disc))
                assert "does not apply" in await c.fails("edit_feature", feature=made["feature"], operation="add", depth=5)
                assert await volume(c) == pytest.approx(48000 + 10 * disc)
            finally:
                await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await block(c, 80, 60, 10)
            moved = (await c.call("move_faces", faces=["face@40,5,0"], distance=5))["feature"]
            await edits(c, moved, ({"distance": 8}, 48000 + 4800), ({"reverse": True}, 48000 - 4800), ({"distance": 2, "reverse": False}, 48000 + 1200))
            assert "above 0" in await c.fails("edit_feature", feature=moved, distance=-3)
            assert await volume(c) == pytest.approx(48000 + 1200)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


async def said(c: Session, *kinds: str) -> set[str]:
    """The descriptions in the cut list that begin with one of these."""
    return {d for row in (await c.call("cut_list"))["items"] if (d := row.get("description", "")).startswith(kinds)}


def test_edits_of_sheet_metal_and_weldments(tmp_path: Path):
    """Flanges, hems, bends and the sheet itself change size, as gussets and end caps do, and the part still unfolds."""

    async def body(c: Session):
        async def rounds() -> set[float]:
            return {f["radius"] for f in (await c.call("list_faces", type="cylinder"))["faces"]}

        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "center_rectangle", "center": [0, 0], "size": [100, 60]})
            base = (await c.call("sheet_metal_base", thickness=1.6, bend_radius=1.6))["feature"]
            await edits(c, base, ({"thickness": 2}, 12000), ({"thickness": 1.6}, 9600))
            assert "No bend has changed" in (await c.call("edit_feature", feature=base, radius=2))["note"]
            await c.call("edge_flange", edges=["edge@0,0,30"], length=15)
            flange = next(f["name"] for f in (await c.call("list_features"))["features"] if f["type"] == "EdgeFlange")
            assert await rounds() == {2, 3.6}
            v = await volume(c)
            await edits(c, flange, ({"length": 25}, v + 100 * 10 * 1.6))
            await c.call("edit_feature", feature=flange, length=20, angle=60)
            assert (await c.call("bounding_box"))["max"][1] == pytest.approx(20 * math.sin(math.radians(60)), abs=1e-3)
            assert (await c.call("edit_feature", feature=flange, radius=4))["now"] == {"length": 20, "angle": 60, "radius": 4}
            assert await rounds() == {4, 5.6}
            hem = await c.call("hem", edges=["edge@0,0,-30"], kind="closed", length=6)
            await edits(c, hem["feature"], ({"length": 9}, await volume(c) + 100 * 3 * 1.6))
            assert "does not apply" in await c.fails("edit_feature", feature=hem["feature"], thickness=2)
            assert (await c.call("flat_pattern"))["thickness"] == 1.6
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "center_rectangle", "center": [0, 0], "size": [100, 20]})
            await c.call("sheet_metal_base", thickness=1.6, bend_radius=1.6)
            await outline(c, {"type": "line", "from": [20, 0, -10], "to": [20, 0, 10]}, on="face@0,0,0", coords="model")
            bend = (await c.call("sketched_bend", fixed=[-20, 0, 0]))["feature"]
            await c.call("edit_feature", feature=bend, angle=45, radius=5)
            leaning = [f["normal"] for f in (await c.call("list_faces", type="plane"))["faces"] if 0.1 < abs(f["normal"][0]) < 0.9]
            assert len(leaning) >= 2 and all(abs(n[0]) == pytest.approx(math.sqrt(0.5), abs=1e-4) for n in leaning) and await rounds() == {5, 6.6}
            up = (await c.call("bounding_box"))["max"][1]
            await c.call("edit_feature", feature=bend, reverse=True)
            assert up > 15 and (await c.call("bounding_box"))["max"][1] == pytest.approx(0, abs=1e-3)
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "polyline", "points": [[300, 0], [0, 0], [0, 200]]}, on="plane:Front")
            await c.call("structural_member", shape="rect_tube", size=[40, 30, 3])
            cap = await c.call("end_cap", thickness=4)
            brace = await c.call("gusset", faces=["face@150,20,0", "face@20,100,0"], size=[80, 60], thickness=5)
            v = await volume(c)
            by_type = {f["type"]: f["name"] for f in (await c.call("list_features"))["features"]}
            plates = lambda: said(c, "GUSSET", "END CAP")  # noqa: E731
            assert await plates() == {"GUSSET 5 THK", "END CAP 4 THK"}
            await edits(c, by_type["Gusset"], ({"thickness": 8}, v + 80 * 60 / 2 * 3))
            await edits(c, by_type["EndCap"], ({"thickness": 6}, v + 80 * 60 / 2 * 3 + 2 * 40 * 30 * 2))
            assert await plates() == {"GUSSET 8 THK", "END CAP 6 THK"}
            assert cap and brace
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_ribs_and_domes(tmp_path: Path):
    """Ribs find their walls, with their thickness where it is asked for, and domes have the volume of the cap; what has no wall is refused."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            v = 0.0
            await outline(c, {"type": "polyline", "points": [[0, 0], [50, 0], [50, 5], [5, 5], [5, 50], [0, 50]], "closed": True}, on="plane:Front")
            v = (await c.call("extrude", depth=40, end="midplane"))["volume_mm3"]
            line = await outline(c, {"type": "line", "from": [5, 25], "to": [25, 5]}, on="plane:Front")
            made = await c.call("rib", thickness=3)
            assert made["type"] == "Rib" and made["added_mm3"] == pytest.approx(600)  # 20 x 20 / 2 x 3
            await edits(c, made["feature"], ({"thickness": 4}, v + 800))
            await c.call("feature_action", features=[made["feature"]], action="delete")
            if line not in await names(c):  # a deleted rib takes its sketch with it
                line = await outline(c, {"type": "line", "from": [5, 25], "to": [25, 5]}, on="plane:Front")
            assert (await c.call("rib", thickness=3, sketch=line, side="one"))["added_mm3"] == pytest.approx(600)
            assert max(f["point"][2] for f in (await c.call("list_faces", type="plane"))["faces"] if abs(f["area_mm2"] - 200) < 1e-3) == pytest.approx(3)
            await outline(c, {"type": "line", "from": [5, 5], "to": [25, 25]}, on="plane:Front")
            before, v = await names(c), await volume(c)
            nowhere = await outline(c, {"type": "line", "from": [10, 60], "to": [20, 60]}, on="plane:Front")
            assert nowhere in await c.fails("rib", thickness=3)
            assert await names(c) == [*before, nowhere] and await volume(c) == pytest.approx(v)
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await block(c, 60, 40, 20)
            await c.call("shell", thickness=2, remove_faces=["face@0,20,0"])
            top = (await c.call("ref_plane", mode="offset", refs=["plane:Top"], distance=15))["feature"]
            await outline(c, {"type": "line", "from": [-20, 0], "to": [20, 0]}, {"type": "line", "from": [0, -10], "to": [0, 10]}, on=f"plane:{top}")
            grid = await c.call("rib", thickness=2, direction="normal")
            assert grid["added_mm3"] == pytest.approx((56 * 2 + 36 * 2 - 4) * 13)  # out to the walls, and down to the floor
            await outline(c, {"type": "circle", "center": [100, 0], "radius": 10})
            boss = (await c.call("extrude", depth=20))["volume_mm3"]
            cap = lambda t: math.pi * t * (300 + t * t) / 6  # noqa: E731
            dome = await c.call("dome", face="face@100,20,0", height=5)
            assert dome["added_mm3"] == pytest.approx(cap(5), rel=2e-4)
            await edits(c, dome["feature"], ({"height": 4}, boss + cap(4)))
            await c.call("feature_action", features=[dome["feature"]], action="delete")
            hollow = await c.call("dome", face="face@100,20,0", height=5, concave=True)
            assert hollow["added_mm3"] == pytest.approx(-cap(5), rel=2e-4)
            tank = await c.call("dome", face="face@100,0,0", height=5, elliptical=True)
            assert tank["added_mm3"] == pytest.approx(2 / 3 * math.pi * 100 * 5, rel=2e-4)
            before, v = await names(c), await volume(c)
            assert "dome" in await c.fails("dome", face="face@110,10,0", height=5, elliptical=True)
            assert await names(c) == before and await volume(c) == pytest.approx(v)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_coordinate_systems(tmp_path: Path):
    """Frames from numbers and from geometry have the axes asked for, and one that cannot have them is refused."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "polyline", "points": [[0, 0], [60, 0], [40, 30], [0, 30]], "closed": True}, on="plane:Front")
            await c.call("extrude", depth=20)
            zero = await c.call("coordinate_system", origin=[10, 20, 30], rotate=[30, 20, 40], name="CNC zero")
            assert zero["feature"] == "CNC zero" and zero["origin_mm"] == [10, 20, 30]
            assert zero["x_axis"] == pytest.approx([0.7198, 0.6877, 0.0945], abs=1e-4) and zero["z_axis"] == pytest.approx([0.342, -0.4698, 0.8138], abs=1e-4)
            assert (await c.call("coordinate_system", rotate=[-90, 0, 0]))["z_axis"] == pytest.approx([0, 1, 0], abs=1e-6)
            k = 1 / math.hypot(20, 30)
            datum = await c.call("coordinate_system", origin="vertex@60,0,20", x="edge@50,15,20", z="face@20,10,20")
            assert datum["origin_mm"] == [60, 0, 20] and datum["z_axis"] == [0, 0, 1]
            assert [abs(a) for a in datum["x_axis"]] == pytest.approx([20 * k, 30 * k, 0], abs=1e-6)
            turned = await c.call("coordinate_system", origin=[60, 0, 20], x="edge@50,15,20", z="face@20,10,20", flip=["x"])
            assert turned["x_axis"] == pytest.approx([-a for a in datum["x_axis"]]) and turned["z_axis"] == [0, 0, 1]
            before = await names(c)
            assert "degrees, and two axes are at 90" in await c.fails("coordinate_system", origin="vertex@60,0,20", x="edge@50,15,20", y="face@20,30,10")
            assert "already a feature" in await c.fails("coordinate_system", name="CNC zero")
            assert await names(c) == before
            await c.call("coordinate_system", origin=[60, 0, 20], rotate=[-90, 0, 0], name="Corner")
            for name in ("framed.step", "framed.x_t", "framed.stl"):
                assert (await c.call("export", path=name, coordinate_system="Corner"))["coordinate_system"] == "Corner"
            assert "not a coordinate system" in await c.fails("export", path="none.step", coordinate_system="Boss-Extrude1")
            await c.call("export", path="own.x_t")  # the model's own frame again
        finally:
            await c.call("close_document")
        for name, low, high in (("framed.step", [-60, 0, 0], [0, 20, 30]), ("framed.x_t", [-60, 0, 0], [0, 20, 30]),
                                ("framed.stl", [-60, 0, 0], [0, 20, 30]), ("own.x_t", [0, 0, 0], [60, 30, 20])):
            await c.call("import_file", path=name)
            try:
                box = await c.call("bounding_box")
                assert box["min"] == pytest.approx(low, abs=1e-3) and box["max"] == pytest.approx(high, abs=1e-3), name
            finally:
                await c.call("close_document")
        await c.call("new_document", kind="assembly")
        try:
            assert (await c.call("coordinate_system", origin=[1, 2, 3], rotate=[90, 0, 0]))["y_axis"] == pytest.approx([0, 0, 1], abs=1e-6)
            assert "given by numbers" in await c.fails("coordinate_system", origin="vertex@0,0,0")
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_control_points_and_setbacks_round_tangent_edges(tmp_path: Path):
    """A variable fillet passes through its control points, also on a chain with vertex radii, and a setback fillet takes the tangent edges."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await block(c, 60, 40, 20)
            blend = await c.call("fillet", kind="variable", edges=["edge@0,20,20"], radii=[3, 3], control_points=[{"position": 50, "radius": 8}])
            assert blend["control_points"] == [{"index": 0, "at": [0, 20, 20], "position": 50, "radius": 8}]
            assert any(math.dist(e["mid"], [0, 20, 12]) < 0.01 for e in (await c.call("list_edges"))["edges"])  # 8 mm in at the middle
            on_the_border = lambda x, r: c.call("measure", refs=[f"edge@{x},20,{20 - r}"])  # noqa: E731  # refused where there is no edge
            out = await c.call("edit_feature", feature=blend["feature"], control_points=[{"index": 0, "position": 80, "radius": 10}])
            assert out["control_points"][0]["position"] == 80 and out["volume_mm3"] < blend["volume_mm3"]
            await on_the_border(18, 10)
            assert "has 1 control points" in await c.fails("edit_feature", feature=blend["feature"], control_points=[{"index": 1, "radius": 4}])
            await c.call("feature_action", features=[blend["feature"]], action="delete")
            top = [e for e in (await c.call("list_edges"))["edges"] if e["start"][1] == e["end"][1] == 20]
            for e in top:  # some of them run against their curve
                at = [s + 0.25 * (t - s) for s, t in zip(e["start"], e["end"])]
                out = await c.call("fillet", kind="variable", edges=["edge@{},{},{}".format(*e["mid"])], radii=[2, 6], control_points=[{"position": 25, "radius": 8}])
                assert out["control_points"] == [{"index": 0, "at": pytest.approx(at), "position": 25, "radius": 8}]
                now = await c.call("list_edges")
                corners = [p for x in now["edges"] for p in (x["start"], x["end"]) if p[1] == 20]
                assert any(math.dist(p, e["start"]) == pytest.approx(2, abs=1e-3) for p in corners) and any(math.dist(p, e["end"]) == pytest.approx(6, abs=1e-3) for p in corners)
                await c.call("feature_action", features=[out["feature"]], action="delete")
            assert len(top) == 4
            before = await names(c)
            assert "not on the filleted edges" in await c.fails("fillet", kind="variable", edges=["edge@0,20,20"], radii=[3, 3], control_points=[{"at": [0, 20, 15], "radius": 8}])
            assert await names(c) == before and await volume(c) == pytest.approx(48000)
            wide = await c.call("fillet", kind="variable", edges=["edge@0,20,20"], radii=[3, 3], control_points=[{"position": 50, "radius": 45}])
            assert "(20.00 mm across)" in wide["warning"]  # SolidWorks makes it, whatever the radius
            await c.call("feature_action", features=[wide["feature"]], action="delete")

            await c.call("fillet", radius=8, edges=["edge@30,10,20"])
            v, a = await volume(c), 8 * math.sqrt(0.5)
            top = ["edge@0,20,20", f"edge@{22 + a},20,{12 + a}", "edge@30,20,0"]  # they run into each other
            ends = [{"vertex": p, "radius": r} for p, r in (([-30, 20, 20], 2), ([22, 20, 20], 3), ([30, 20, 12], 4), ([30, 20, -20], 5))]
            chain = await c.call("fillet", kind="variable", edges=top, vertex_radii=ends, control_points=[
                {"at": [30, 20, 0], "radius": 6}, {"edge": top[0], "position": 25, "radius": 1.5}])
            assert {(cp["position"], cp["radius"]) for cp in chain["control_points"]} == {(25, 1.5), (37.5, 6)} and len(chain["vertex_radii"]) == 4
            await on_the_border(-17, 1.5)
            await c.call("feature_action", features=[chain["feature"]], action="delete")

            corner = ["edge@0,20,20", "edge@-30,20,0", "edge@-30,10,20"]
            back = [{"vertex": [-30, 20, 20], "distance": 6}]
            whole = await c.call("fillet", radius=3, edges=corner, setback=back)
            assert whole["edges_used"] == 5 and "2 edges" in whole["note"]
            await c.call("feature_action", features=[whole["feature"]], action="delete")
            listed = await c.call("fillet", radius=3, edges=corner + top[1:], setback=back, tangent_propagation=False)
            assert listed["volume_mm3"] == pytest.approx(whole["volume_mm3"], abs=1e-3) and whole["volume_mm3"] < v
            await c.call("feature_action", features=[listed["feature"]], action="delete")
            few = await c.call("fillet", radius=3, edges=corner, setback=back, tangent_propagation=False)
            assert few["edges_used"] == 3 and few["volume_mm3"] > whole["volume_mm3"] + 10
        finally:
            await c.call("close_document")

    run(tmp_path, body)
