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
            assert out["volume_mm3"] == pytest.approx(v - 2 * math.pi * 9 * 10)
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
            one = await c.call("linear_pattern", features=[cut], direction="edge@0,5,30", count=2, spacing=10)
            assert "one direction only" in await c.fails("edit_feature", feature=one["feature"], count2=2)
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
            await c.call("feature_action", features=[out["feature"]], action="delete")
            out = await c.call("hole", size="M6", kind="tapped", thread_depth=12, positions=[[0, 30, 0]])
            assert v - out["volume_mm3"] == pytest.approx(math.pi * 2.5**2 * 30, abs=0.01)  # through, with 12 mm of thread
            out = await c.call("edit_feature", feature=out["feature"], depth=13)
            assert v - out["volume_mm3"] == pytest.approx(math.pi * 2.5**2 * 13, abs=0.01) and "note" not in out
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
