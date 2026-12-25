"""Direct editing of imported parts, turning them into features, and checks by rays, against a real SolidWorks.
Run with: pytest -m integration tests/test_integration_direct.py"""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run
from test_integration_features import block, drilled, names, outline, volume

pytestmark = pytest.mark.integration
needs_solidworks()


async def imported(c: Session) -> None:
    """The open part goes out as a STEP file and comes back without its features."""
    await c.call("export", path="part.step")
    await c.call("close_document", save=False)
    await c.call("import_file", path="part.step")


def test_faces_shift_and_tilt(tmp_path: Path):
    """On an imported plate a counterbore and a boss go to another place whole, an end face tilts by the sign of its edge, a
    counterbore goes round an axis, and a move that cannot be made leaves the tree as it was."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        await block(c, 120, 80, 20)
        await c.call("hole", size="M6", kind="counterbore", positions=[[-20, 20, -25]])
        await c.call("hole", size="Ø6.6", fastener="drill", positions=[[-50, 20, -30]])
        await outline(c, {"type": "circle", "center": [20, 20, 10], "radius": 8}, on="face@20,20,0", coords="model")
        await c.call("extrude", depth=10)
        await imported(c)

        async def hole(diameter_of_head) -> list[float]:
            return next(h["positions"][0] for h in (await c.call("recognize_features", kinds=["holes"]))["holes"] if h.get("head_diameter") == diameter_of_head)

        try:
            v = await volume(c)
            out = await c.call("move_faces", faces=["face@-16.7,5,-25"], translate=[4, 0, 2])  # the bore is enough
            assert out["volume_change_mm3"] == pytest.approx(0, abs=0.01) and out["moved_by"] == [4, 0, 2]
            assert await hole(11) == pytest.approx([-16, 20, -23], abs=1e-3)
            out = await c.call("move_faces", faces=["face@28,25,10", "face@20,30,10"], translate=[6, 0, -4])
            assert out["volume_change_mm3"] == pytest.approx(0, abs=0.01)
            out = await c.call("move_faces", faces=["face@26,30,6"], translate=[2, 3, 0])
            assert out["volume_change_mm3"] == pytest.approx(math.pi * 64 * 3, abs=0.01)
            assert await volume(c) == pytest.approx(v + math.pi * 64 * 3, abs=0.02)

            wedge = lambda a: 80 * 20**2 / 2 * math.tan(math.radians(a))  # noqa: E731
            for angle in (5, -5):
                out = await c.call("move_faces", faces=["face@60,10,30"], about="edge@60,0,30", angle=angle)
                side = out["turned"]["direction"][2]  # counted about +z a positive turn leans it inwards
                assert abs(side) == 1 and out["volume_change_mm3"] == pytest.approx(-side * wedge(angle), abs=0.05)
                await c.call("feature_action", features=[out["feature"]], action="delete")

            before, v = await names(c), await volume(c)
            assert "slide within themselves" in await c.fails("move_faces", faces=["face@-50,10,-26.7"], translate=[0, 5, 0])
            await c.fails("move_faces", faces=["face@-50,10,-26.7"], translate=[0, 0, -20])  # right out of the plate
            assert "no straight edge" in await c.fails("move_faces", faces=["face@60,10,30"], about="face@60,10,30", angle=5)
            assert await names(c) == before and await volume(c) == pytest.approx(v)

            axis = await c.call("ref_axis", refs=["plane:Front", "plane:Right"])
            turned = await c.call("move_faces", faces=["face@-12.7,5,-23"], about=f"axis:{axis['feature']}", angle=30)
            assert turned["volume_change_mm3"] == pytest.approx(0, abs=0.01)
            co, si = math.cos(math.radians(30)), math.sin(math.radians(30))
            up = turned["turned"]["direction"][1]
            assert await hole(11) == pytest.approx([-16 * co - up * 23 * si, 20, up * 16 * si - 23 * co], abs=1e-3)
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def cyl(d: float, h: float) -> float:
    return math.pi / 4 * d * d * h


def test_holes_of_an_import_become_features(tmp_path: Path):
    """Holes with sizes from the tables and of their own, made by hole(), come back from a STEP file as features of the same volume,
    whose dimensions then change them; what is no such hole is left alone."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        v = (await block(c, 120, 80, 20))["volume_mm3"]

        async def cut(tool: str, less: float, **args) -> dict:
            nonlocal v
            out = await c.call(tool, **args)
            assert out["volume_mm3"] - v == pytest.approx(-less, abs=0.02), args
            v = out["volume_mm3"]
            return out

        m6 = cyl(11, 6.4) + cyl(6.6, 13.6)
        await cut("hole", 3 * m6, size="M6", kind="counterbore", positions=[[x, 20, -25] for x in (-20, 0, 20)])
        # hole() with sizes that are in no table
        own = await cut("hole", cyl(12, 7.5) + cyl(7, 12.5), size="M6", kind="counterbore", positions=[[-45, 20, -25]], diameter=7, head_diameter=12, head_depth=7.5)
        assert own["own_sizes"] == {"diameter": 7, "head_diameter": 12, "head_depth": 7.5} and own["feature"] == "Counterbore 7 x 12 x 7.5 Hole1"
        await cut("hole", 2 * cyl(7.3, 20), size="Ø8", positions=[[45, 20, -25], [45, 20, -10]], diameter=7.3)
        await cut("hole", drilled(7.3, 12), size="Ø8", positions=[[45, 20, 10]], diameter=7.3, depth=12)
        rim = math.tan(math.radians(41))  # a countersink of 82 degrees, Ø12 on 6: (12 - 6) / 2 / tan(41) deep
        await cut("hole", math.pi / 12 * (144 + 72 + 36) * 3 / rim + cyl(6, 20 - 3 / rim), size="M5", kind="countersink", positions=[[45, 20, 28]], diameter=6, head_diameter=12, head_angle=82)
        await cut("hole", drilled(5, 12), size="Ø5", positions=[[20, 20, 25]], depth=12)
        # one with a flat bottom, and one with both edges broken by 0.6
        await outline(c, {"type": "circle", "center": [0, 20, 25], "radius": 5}, on="face@0,20,0", coords="model")
        await cut("extrude", cyl(10, 5), cut=True, depth=5)
        await cut("hole", cyl(6, 20), size="Ø6", positions=[[-20, 20, 25]])
        await cut("chamfer", 2 * (math.pi / 12 * (7.2**2 + 7.2 * 6 + 36) * 0.6 - cyl(6, 0.6)), distance=0.6, edges=["edge@-17,20,25", "edge@-17,0,25"])
        await outline(c, {"type": "rounded_rectangle", "corner1": [-55, 20, 0], "corner2": [-35, 20, 12], "radius": 3}, on="face@0,20,0", coords="model")
        await c.call("extrude", cut=True, depth=6)
        await imported(c)
        try:
            v = await volume(c)
            before = await names(c)
            assert "Nothing was converted" in await c.fails("convert_to_features", faces=["face@-35,17,6"], what="holes")  # a wall of the pocket
            assert "M6 tapped hole, through: " in await c.fails("convert_to_features", faces=["face@48.65,10,-25"], what="holes", thread="M6")  # Ø7.3 is not its drill
            assert await names(c) == before and await volume(c) == pytest.approx(v)

            out = await c.call("convert_to_features", faces=["face@-16.7,5,-25"], what="holes")  # one bore takes all three
            (cb,) = out["converted"]
            assert cb["count"] == 3 and out["volume_change_mm3"] == pytest.approx(0, abs=0.01) and out["not_converted"] == {"holes": 8}
            assert {6.6, 11, 6.4} <= set(cb["dimensions"].values())
            head = next(n for n, x in cb["dimensions"].items() if x == 6.4)
            await c.call("set_dimensions", values={head: 8})
            assert await volume(c) - v == pytest.approx(-3 * math.pi / 4 * (11**2 - 6.6**2) * 1.6, abs=0.02)
            await c.call("set_dimensions", values={head: 6.4})

            rest = ["face@-41.5,5,-25", "face@48.65,10,-25", "face@48.65,15,10", "face@48,5,28", "face@5,17,25", "face@-17,10,25"]
            out = await c.call("convert_to_features", faces=rest, what="holes")
            assert [(r["count"], r["was"].split(",")[0]) for r in out["converted"]] == [
                (1, "counterbore hole Ø7"), (2, "plain hole Ø7.3"), (1, "plain hole Ø7.3"), (1, "countersink hole Ø6"), (1, "plain hole Ø10"), (1, "plain hole Ø6")]
            assert "skipped" not in out and out["volume_change_mm3"] == pytest.approx(0, abs=0.05) and out["not_converted"] == {"holes": 1}
            tapped = await c.call("convert_to_features", faces=["face@22.5,15,25"], what="holes", thread="M6")
            assert tapped["converted"][0]["was"] == "M6 tapped hole, 12 deep" and tapped["not_converted"] == {"holes": 0}
            assert await volume(c) == pytest.approx(v, abs=0.05)
            assert "belongs to" in await c.fails("convert_to_features", faces=["face@22.5,15,25"], what="holes")  # it is a feature now
            assert (await c.call("list_features"))["rebuild_errors"] == 0
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_fillets_and_pockets_of_an_import_become_features(tmp_path: Path):
    """A rounded corner, a plain pocket, one with a fillet round its floor and a window come back as features; a new radius and a
    new depth then change the volume by what was reckoned; so does a pocket with a hole in its floor, and the hole stays."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        await block(c, 120, 80, 20)
        await c.call("fillet", radius=6, edges=["edge@60,10,40"])
        for x, depth in ((-40, 6), (0, 8), (40, 5)):
            await outline(c, {"type": "rounded_rectangle", "corner1": [x - 15, 20, -30], "corner2": [x + 15, 20, -14], "radius": 3}, on="face@0,20,30", coords="model")
            await c.call("extrude", cut=True, depth=depth)
        await c.call("fillet", radius=1, faces=["face@0,12,-22"])  # round the floor of the second
        await c.call("hole", size="Ø5", positions=[[40, 15, -22]])  # in the floor of the third
        await outline(c, {"type": "rectangle", "corner1": [-20, 20, 5], "corner2": [10, 20, 20]}, on="face@0,20,30", coords="model")
        await c.call("extrude", cut=True, end="through_all")
        await imported(c)
        try:
            v = await volume(c)
            out = await c.call("convert_to_features", faces=[f"face@{60 - 6 + 6 * math.sqrt(0.5):.6f},10,{40 - 6 + 6 * math.sqrt(0.5):.6f}"], what="fillets")
            assert out["converted"][0]["was"] == "fillet R6" and await volume(c) == pytest.approx(v, abs=0.01)
            assert (await c.call("edit_feature", feature=out["converted"][0]["features"][0], radius=8))["volume_mm3"] - v == pytest.approx(-(1 - math.pi / 4) * 28 * 20, abs=0.02)
            v = await volume(c)

            out = await c.call("convert_to_features", faces=["face@-40,14,-22", "face@0,12,-22", "face@50,15,-22", "face@-20,10,12", "face@0,20,30"], what="pockets")
            assert [r["was"] for r in out["converted"]] == ["pocket 30 x 16 R3, 6 deep", "pocket 30 x 16 R3, 8 deep", "pocket 30 x 16 R3, 5 deep", "pocket 30 x 15, through"]
            assert ["belongs to no pocket" in s["why"] for s in out["skipped"]] == [True] and out["not_converted"] == {"pockets": 0}
            assert out["volume_change_mm3"] == pytest.approx(0, abs=0.03) and len(out["converted"][1]["features"]) == 2  # the cut and its fillet
            assert [sorted(r["dimensions"].values()) for r in out["converted"]] == [[6], [1, 8], [5], []]  # a window has none
            (hole,) = (await c.call("recognize_features", kinds=["holes"]))["holes"]
            assert (hole["diameter"], hole["depth"], hole["through"], hole["positions"]) == (5, 15, True, [pytest.approx([40, 15, -22], abs=1e-3)])
            deeper = await c.call("edit_feature", feature=out["converted"][0]["features"][0], depth=9)
            assert deeper["volume_mm3"] - v == pytest.approx(-3 * (30 * 16 - (4 - math.pi) * 9), abs=0.05)
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_a_whole_plate_becomes_features(tmp_path: Path):
    """FeatureWorks reads a STEP file with the usual things in it. The part stays the same shape, with the datum on its new face,
    and its length, a pocket and a counterbore then follow their dimensions."""

    async def body(c: Session):
        cyl = lambda d, h: math.pi / 4 * d**2 * h  # noqa: E731
        corner = 1 - math.pi / 4  # what a round corner of radius 1 leaves out of the square
        await c.call("new_document", kind="part")
        await block(c, 100, 60, 20)
        await c.call("hole", size="Ø8.0", positions=[[-40, 20, 20], [40, 20, 20]])
        await c.call("hole", size="Ø6.0", positions=[[-40, 20, -20]], depth=10)
        await c.call("hole", size="M6", kind="counterbore", positions=[[40, 20, -20]])
        await outline(c, {"type": "rounded_rectangle", "corner1": [-15, 20, -10], "corner2": [15, 20, 10], "radius": 4}, on="face@0,20,0", coords="model")
        await c.call("extrude", cut=True, depth=6)
        await outline(c, {"type": "circle", "center": [0, 0], "radius": 8}, on="face@0,0,0")
        await c.call("extrude", depth=8)
        await c.call("fillet", radius=6, edges=[f"edge@{x},10,{z}" for x in (-50, 50) for z in (-30, 30)])
        await c.call("chamfer", distance=1, edges=["edge@0,20,30"])  # it goes on round the corners
        pocket = 30 * 20 - 4 * corner * 16
        rim = 0.5 * (2 * 88 + 2 * 48 + 2 * math.pi * (6 - 1 / 3))
        v = 120000 - 2 * cyl(8, 20) - drilled(6, 10) - cyl(11, 6.4) - cyl(6.6, 13.6) - 6 * pocket + cyl(16, 8) - 4 * corner * 36 * 20 - rim
        await imported(c)
        try:
            await c.call("add_datum", face="face@0,20,25", label="A")
            assert await volume(c) == pytest.approx(v, abs=0.01)
            out = await c.call("convert_to_features")
            assert out["after"]["volume_mm3"] == pytest.approx(v, abs=0.01) and out["after"]["size_mm"] == out["before"]["size_mm"] == [100, 28, 60]
            assert not {"left_as_import", "not_fully_defined", "dangling"} & set(out) and "no longer follows its file (part.step<1>)" in out["note"]
            rows = {r["feature"]: r for r in out["converted"]}
            assert {"Ø8 Hole1", "Ø6 Hole1", "Counterbore 6.6 x 11 x 6.4 Hole1"} <= set(rows) and rows["Ø8 Hole1"]["count"] == 2
            assert not [n for n in rows["Ø8 Hole1"]["dimensions"] if "Depth" in n] and 10 in rows["Ø6 Hole1"]["dimensions"].values()  # nothing follows the depth of a through hole
            await c.call("rebuild", force=True)
            assert await volume(c) == pytest.approx(v, abs=0.01)
            assert sorted(r["type"] for r in rows.values()).count("Fillet") == 2 and [r["dimensions"] for r in rows.values() if r["type"] == "Chamfer"][0].popitem()[1] in (1, 45)
            assert (await c.call("list_features"))["rebuild_errors"] == 0

            async def change(feature: str, was: float, to: float) -> float:
                """The first dimension of a feature with this value gets another; what the volume gains."""
                name = next(n for n, x in rows[feature]["dimensions"].items() if x == was and "@Plane" not in n)
                before = await volume(c)
                await c.call("set_dimensions", values={name: to})
                return await volume(c) - before

            cut = next(n for n, r in rows.items() if r["type"] == "ICE")
            assert await change(cut, 6, 8) == pytest.approx(-2 * pocket, abs=0.01)
            assert await change("Counterbore 6.6 x 11 x 6.4 Hole1", 6.4, 8) == pytest.approx(-1.6 * (cyl(11, 1) - cyl(6.6, 1)), abs=0.01)
            base = next(n for n, r in rows.items() if r["type"] == "Extrusion")
            assert await change(base, 50, 60) == pytest.approx(10 * 60 * 20 - 2 * 10 * 0.5, abs=0.01)  # one end goes out, the edges with it
            assert (await c.call("list_features"))["rebuild_errors"] == 0
            assert "its features already" in await c.fails("convert_to_features")
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_a_turned_part_and_what_stays_an_import(tmp_path: Path):
    """A shaft becomes one revolve whose diameters can be set; of a loft with a hole only the hole is read, and the rest is told."""

    async def body(c: Session):
        async def again(name: str) -> None:  # Parasolid has no link to its file
            await c.call("export", path=name)
            await c.call("close_document", save=False)
            await c.call("import_file", path=name)

        await c.call("new_document", kind="part")
        points = [[0, 0], [10, 0], [10, 30], [15, 30], [15, 50], [8, 50], [8, 75], [0, 75]]
        await outline(c, {"type": "polyline", "points": points, "closed": True}, {"type": "centerline", "from": [0, 0], "to": [0, 75]}, on="plane:Front")
        await c.call("revolve")
        await c.call("chamfer", distance=1, edges=["edge@0,0,10", "edge@0,75,8"])
        v = math.pi * (10**2 * 30 + 15**2 * 20 + 8**2 * 25) - math.pi * (10 - 1 / 3 + 8 - 1 / 3)
        await again("shaft.x_t")
        try:
            out = await c.call("convert_to_features")
            assert [r["type"] for r in out["converted"]] == ["Revolution", "Chamfer"] and out["after"]["volume_mm3"] == pytest.approx(v, abs=0.01) and "note" not in out
            name = next(n for n, x in out["converted"][0]["dimensions"].items() if x == 15)
            await c.call("set_dimensions", values={name: 20})
            assert await volume(c) == pytest.approx(v + math.pi * (20**2 - 15**2) * 20, abs=0.02)
        finally:
            await c.call("close_document", save=False)

        await c.call("new_document", kind="part")
        base = await outline(c, {"type": "center_rectangle", "center": [0, 0], "size": [40, 30]})
        plane = (await c.call("ref_plane", mode="offset", refs=["plane:Top"], distance=30))["feature"]
        top = await outline(c, {"type": "ellipse", "center": [0, 0], "radius_x": 12, "radius_y": 8}, on=f"plane:{plane}")
        await c.call("loft", profiles=[base, top])
        await c.call("hole", size="Ø6.0", positions=[[0, 30, 0]])
        await again("loft.x_t")
        try:
            v = await volume(c)
            out = await c.call("convert_to_features")
            assert [r["feature"] for r in out["converted"]] == ["Ø6 Hole1"] and out["left_as_import"]["faces"] == 6 and out["left_as_import"]["surfaces"]["free-form"] == 4
            assert await volume(c) == pytest.approx(v, abs=0.01)
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_a_shape_that_does_not_come_out_is_put_back(tmp_path: Path):
    """An outline that is not quite square keeps its shape at the cost of its dimensions, also when everything is built again, and the
    other outlines have theirs. Of a wing section FeatureWorks makes a much thicker one and calls that a success: the import is there
    again, with its datum."""

    async def body(c: Session):
        async def again(name: str) -> None:
            await c.call("export", path=name)
            await c.call("close_document", save=False)
            await c.call("import_file", path=name)

        await c.call("new_document", kind="part")
        await outline(c, {"type": "polyline", "points": [[0, 0], [80, 0.003], [80, 50], [0, 50]], "closed": True})
        await c.call("extrude", depth=12)
        await again("crooked.x_t")
        try:
            v = 80 * 50 * 12 - 80 * 0.003 / 2 * 12
            out = await c.call("convert_to_features")
            assert out["after"]["volume_mm3"] == pytest.approx(v, abs=0.01) and len(out["not_fully_defined"]) == 1 and "up to 0.003 mm off" in out["note"]
            assert [r["type"] for r in out["converted"]] == ["RefPlane", "Extrusion"]
            await c.call("rebuild", force=True)
            assert await volume(c) == pytest.approx(v, abs=0.01)
        finally:
            await c.call("close_document", save=False)

        await c.call("new_document", kind="part")
        await block(c, 120, 60, 20)
        square = lambda x, off=0.0: {"type": "polyline", "points": [[x, -20], [x + 20, -20 + off], [x + 20, 20], [x, 20]], "closed": True}  # noqa: E731
        await outline(c, square(-50), square(-10, 0.01), square(30), on="face@0,20,0")
        await c.call("extrude", cut=True, depth=5)
        await again("pockets.x_t")
        try:
            v = 120 * 60 * 20 - 5 * (3 * 20 * 40 - 20 * 0.01 / 2)
            out = await c.call("convert_to_features")
            assert out["after"]["volume_mm3"] == pytest.approx(v, abs=0.01) and len(out["not_fully_defined"]) == 1 and "up to 0.01 mm off" in out["note"]
            pockets = [{n: x for n, x in r["dimensions"].items() if "@Sketch" in n} for r in out["converted"] if r["type"] == "ICE"]
            assert len(pockets) == 3 and sorted(bool(p) for p in pockets) == [False, True, True] and not any(out["not_fully_defined"][0] in n for p in pockets for n in p)
            await c.call("rebuild", force=True)
            assert await volume(c) == pytest.approx(v, abs=0.01)
        finally:
            await c.call("close_document", save=False)

        await c.call("new_document", kind="part")
        await outline(c, {"type": "airfoil", "naca": "2412", "chord": 80, "origin": [0, 0]})
        await c.call("extrude", depth=30)
        await again("wing.x_t")
        try:
            top = next(f for f in (await c.call("list_faces", type="plane"))["faces"] if f["normal"][1] > 0.5)
            await c.call("add_datum", face="face@" + ",".join(str(v) for v in top["point"]), label="A")
            v, before = await volume(c), await names(c)
            says = await c.fails("convert_to_features")
            assert "Nothing was converted, the part has its import back" in says and "What hangs" not in says
            assert await names(c) == before and await volume(c) == pytest.approx(v, abs=0.01)
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_what_featureworks_is_not_given(tmp_path: Path):
    """A part it would answer with a message box is refused with the reason, and one that an open assembly uses only on demand, as
    its mates break."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        await block(c, 40, 40, 10)
        assert "its features already" in await c.fails("convert_to_features")
        await block(c, 10, 10, 10, at=(60, 0), merge=False)
        await imported(c)
        try:
            before = await names(c)
            assert "it holds 2 solid and 0 surface bodies" in await c.fails("convert_to_features")
            assert await names(c) == before  # the link to the file is still there
        finally:
            await c.call("close_document", save=False)

        await c.call("new_document", kind="part")
        await block(c, 40, 40, 10)
        await c.call("export", path="plate.x_t")
        await c.call("close_document", save=False)
        await c.call("import_file", path="plate.x_t", save_as="plate.sldprt")
        await outline(c, {"type": "circle", "center": [0, 0], "radius": 3})
        assert "beside the import it has Sketch1" in await c.fails("convert_to_features")
        await c.call("feature_action", features=["Sketch1"], action="delete")
        await c.call("dimxpert", action="auto", datums=["face@0,10,0", "face@-20,5,0", "face@0,5,-20"])
        assert "has a DimXpert scheme" in await c.fails("convert_to_features")
        await c.call("dimxpert", action="clear")  # as it advises; the part is converted below
        await c.call("save_document")
        await c.call("new_document", kind="part")
        await block(c, 10, 10, 5)
        await c.call("hole", size="Ø5.0", positions=[[0, 5, 0]])
        await c.call("export", path="nut.x_t")
        await c.call("close_document", save=False)
        await c.call("import_file", path="nut.x_t")
        thread = (await c.call("cosmetic_thread", edge="edge@2.5,5,0", note="M6x1", diameter=6))["feature"]
        assert "is on the import and would go with it" in await c.fails("convert_to_features")
        await c.call("feature_action", features=[thread], action="delete")
        assert (await c.call("convert_to_features"))["after"]["volume_mm3"] == pytest.approx(500 - math.pi * 2.5**2 * 5, abs=0.01)
        await c.call("close_document", save=False)
        await c.call("new_document", kind="part")
        await block(c, 10, 10, 5)
        await c.call("save_document", path="pin.sldprt")
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="plate.sldprt", fix=True)
            await c.call("insert_component", path="pin.sldprt", position=[0, 40, 0])
            await c.call("add_mate", type="coincident", refs=["face@plate-1/0,10,0", "face@pin-1/0,40,0"])
            await c.call("save_document", path="stack.sldasm")
            await c.call("activate_document", name="plate.sldprt")
            before = await names(c)
            assert "stack.sldasm uses this part" in (await c.fails("convert_to_features")).replace("SLDASM", "sldasm") and await names(c) == before
            out = await c.call("convert_to_features", break_references=True)
            assert out["after"]["volume_mm3"] == pytest.approx(16000, abs=0.01) and "Check the mates" in out["note"]
            await c.call("activate_document", name="stack.sldasm")
            await c.call("rebuild")
            assert (await c.call("list_mates"))["in_error"] == 1
        finally:
            for name in ("stack.sldasm", "pin.sldprt", "plate.sldprt"):
                await c.call("close_document", name=name, save=False)

    run(tmp_path, body)


def test_offsets_end_up_where_they_were_to_go(tmp_path: Path):
    """On an imported plate a flat end, a bore, a boss and the cone of a countersink are offset along their outward normals; the
    check of where they are finds nothing wrong, and says so by saying nothing."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        await block(c, 120, 80, 20)
        await c.call("hole", size="Ø6.6", fastener="drill", positions=[[-40, 20, -20]])
        await c.call("hole", size="M5", kind="countersink", positions=[[0, 20, -20]], diameter=6, head_diameter=12, head_angle=90)
        await outline(c, {"type": "circle", "center": [30, 20, 10], "radius": 8}, on="face@30,20,0", coords="model")
        await c.call("extrude", depth=10)
        await imported(c)
        try:
            v = await volume(c)
            for face, by, more in (("face@60,10,0", 2, 2 * 80 * 20), ("face@-36.7,10,-20", -0.5, cyl(6.6, 20) - cyl(7.6, 20)), ("face@38,25,10", 1, cyl(18, 10) - cyl(16, 10))):
                out = await c.call("move_faces", faces=[face], distance=by)
                assert out["volume_mm3"] - v == pytest.approx(more, abs=0.02) and "note" not in out and out["dimensions"] == [f"D1@{out['feature']}"], face
                v = out["volume_mm3"]
            # the cone goes 0.5 into the material: with 45 degrees Ø12 becomes 12 + 2 * 0.5 * sqrt 2, down to the same bore
            wide = 12 + math.sqrt(2)
            cone = lambda d: math.pi / 12 * (d * d + 6 * d + 36) * (d - 6) / 2 - cyl(6, (d - 6) / 2)  # noqa: E731
            out = await c.call("move_faces", faces=["face@4.5,18.5,-20"], distance=-0.5)
            assert out["volume_mm3"] - v == pytest.approx(cone(12) - cone(wide), abs=0.02) and "note" not in out
            v = out["volume_mm3"]
            out = await c.call("move_faces", faces=[f"face@5,{25 - wide / 2},-20"], translate=[10, 0, 0])  # by its countersink the hole goes whole
            assert out["volume_mm3"] == pytest.approx(v, abs=0.02)
            await c.call("measure", refs=["face@13,5,-20"])
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_holes_and_windows_of_one_wall_stay_in_it(tmp_path: Path):
    """Holes with end='up_to_next' go through one wall of an open box only. Back from a STEP file they and a window become features
    that do so too, and the holes in line through two lugs become one feature for each lug, which widens that lug alone."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        await block(c, 80, 60, 30)
        await outline(c, {"type": "rectangle", "corner1": [-30, 30, -20], "corner2": [30, 30, 20]}, on="face@0,30,0", coords="model")
        v = (await c.call("extrude", cut=True, depth=25))["volume_mm3"]
        wall = {"cone": math.pi / 12 * (144 + 72 + 36) * 3 + cyl(6, 7), "head": cyl(11, 6.4) + cyl(6.6, 3.6), "drill": cyl(6.6, 10), "tap": cyl(5, 10)}
        for less, x, args in (("head", 0, {"size": "M6", "kind": "counterbore"}), ("drill", -20, {"size": "Ø6.6", "fastener": "drill"}), ("tap", 12, {"size": "M6", "kind": "tapped"}),
                              ("cone", 24, {"size": "M5", "kind": "countersink", "diameter": 6, "head_diameter": 12, "head_angle": 90})):
            out = await c.call("hole", positions=[[x, 18, 30]], end="up_to_next", **args)
            assert out["volume_mm3"] - v == pytest.approx(-wall[less], abs=0.02), less  # through the far wall as well it would be more
            v = out["volume_mm3"]
        await outline(c, {"type": "rectangle", "corner1": [40, 10, -8], "corner2": [40, 20, 8]}, on="face@40,15,0", coords="model")
        out = await c.call("extrude", cut=True, end="up_to_next")
        assert out["volume_mm3"] - v == pytest.approx(-16 * 10 * 10, abs=0.02)
        await imported(c)
        try:
            v = await volume(c)
            out = await c.call("convert_to_features", faces=["face@35,15,8"], what="pockets")
            (row,) = out["converted"]
            assert "through" in row["was"] and row["dimensions"] == {} and "no dimensions of its own" in row["note"] and "move_faces" in row["note"]
            out = await c.call("convert_to_features", faces=["face@3.3,18,22", "face@-16.7,18,25", "face@27,18,22"], what="holes")
            assert [r["was"].split(" hole")[0] for r in out["converted"]] == ["counterbore", "plain", "countersink"] and "skipped" not in out and not [r for r in out["converted"] if "note" in r]
            out = await c.call("convert_to_features", faces=["face@14.5,18,25"], what="holes", thread="M6")
            assert "note" not in out["converted"][0] and await volume(c) == pytest.approx(v, abs=0.05)
            hole = await c.call("hole", size="Ø6.6", fastener="drill", positions=[[-20, 10, 30]], end="up_to_next")
            wider = await c.call("edit_feature", feature=hole["feature"], size="Ø8", standard="iso", fastener="drill")  # still through this wall only
            assert wider["volume_mm3"] - hole["volume_mm3"] == pytest.approx(cyl(6.6, 10) - cyl(8, 10), abs=0.02)
        finally:
            await c.call("close_document", save=False)

        await c.call("new_document", kind="part")
        await block(c, 40, 40, 40)
        await outline(c, {"type": "rectangle", "corner1": [-10, 40, -20], "corner2": [10, 40, 20]}, on="face@15,40,0", coords="model")
        await c.call("extrude", cut=True, depth=30)
        await outline(c, {"type": "circle", "center": [20, 25, 0], "radius": 4}, on="face@20,35,0", coords="model")
        await c.call("extrude", cut=True, end="through_all")
        await imported(c)
        try:
            v = await volume(c)
            out = await c.call("convert_to_features", faces=["face@15,29,0", "face@-15,29,0"], what="holes")
            assert [r["count"] for r in out["converted"]] == [1, 1] and await volume(c) == pytest.approx(v, abs=0.02)
            for n, row in enumerate(out["converted"], 1):
                assert "note" not in row
                await c.call("set_dimensions", values={next(k for k, d in row["dimensions"].items() if d == 8): 10})
                assert await volume(c) - v == pytest.approx(-n * (cyl(10, 10) - cyl(8, 10)), abs=0.02)
            assert (await c.call("list_features"))["rebuild_errors"] == 0
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_holes_that_end_at_the_next_face_beside_other_bodies_and_corners(tmp_path: Path):
    """A wall that another body touches, the tips of another hole and of an ogive, a box with rounded inside corners, a tube on a core,
    and a tube from a STEP file, whose bore comes in halves, with its seam in line with the hole: a hole ends where its drill leaves the
    wall, whole, or is refused."""

    async def body(c: Session):
        async def bodies() -> list[float]:
            return sorted(b["volume_mm3"] for b in (await c.call("list_bodies"))["bodies"])

        async def ring() -> None:
            await c.call("new_document", kind="part")
            await outline(c, *({"type": "circle", "center": [0, 0], "radius": r} for r in (20, 15)), on="plane:Front")
            await c.call("extrude", depth=60)

        await c.call("new_document", kind="part")
        try:
            await block(c, 40, 30, 20)
            await outline(c, {"type": "rectangle", "corner1": [-12, 20, -8], "corner2": [12, 20, 8]}, on="face@0,20,0", coords="model")
            await c.call("extrude", depth=8, merge=False)
            await c.call("hole", size="Ø6.6", fastener="drill", positions=[[-6, 0, 0]], end="up_to_next")
            await c.call("hole", size="M6", kind="tapped", positions=[[6, 0, 0]], end="up_to_next")
            assert await bodies() == pytest.approx([24 * 16 * 8, 40 * 30 * 20 - cyl(6.6, 20) - cyl(5, 20)], abs=0.02)
            await c.call("hole", size="Ø6.6", fastener="drill", positions=[[16, 0, 0]], depth=8)
            await c.call("hole", size="Ø6.6", fastener="drill", positions=[[16, 20, 0]], end="up_to_next")  # onto its tip, where the cone has no normal
            assert await bodies() == pytest.approx([24 * 16 * 8, 40 * 30 * 20 - 2 * cyl(6.6, 20) - cyl(5, 20)], abs=0.02)
        finally:
            await c.call("close_document", save=False)

        await c.call("new_document", kind="part")
        try:
            sides = [{"type": "line", "from": a, "to": b} for a, b in (([0, 50], [0, 0]), ([0, 0], [20, 0]), ([20, 0], [20, 10]))]
            await outline(c, {"type": "centerline", "from": [0, 0], "to": [0, 60]}, *sides, {"type": "spline", "points": [[20, 10], [14, 30], [0, 50]]}, on="plane:Front")
            await c.call("revolve")
            out = await c.call("hole", size="Ø4", fastener="drill", positions=[[0, 0, 0]], end="up_to_next")  # out at the tip of an ogive
            assert "blind and 50.01 mm deep" in out["note"]
        finally:
            await c.call("close_document", save=False)

        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "center_rectangle", "center": [0, 0], "size": [40, 40]}, on="plane:Front")
            await c.call("extrude", depth=60)
            await outline(c, {"type": "center_rectangle", "center": [0, 0], "size": [34, 34]}, on="face@0,0,60")
            await c.call("extrude", cut=True, end="through_all")
            v = (await c.call("fillet", edges=["edge@17,17,30", "edge@-17,17,30"], radius=3))["volume_mm3"]
            tree = (await c.call("list_features"))["features"]
            drill = {"size": "Ø6.6", "fastener": "drill", "end": "up_to_next"}
            assert "would stay partly closed" in await c.fails("hole", positions=[[13, 20, 15]], **drill)
            assert "comes out on an edge, where two faces meet" in await c.fails("hole", positions=[[14, 20, 15]], **drill)
            assert (await c.call("list_features"))["features"] == tree and await volume(c) == v
            await c.call("hole", positions=[[0, 20, 15]], **drill)
            out = await c.call("hole", size="Ø6.6", fastener="drill", positions=[[13, 20, 40]], depth=5)  # as the refusal advises, through the rounded corner
            assert out["volume_mm3"] - v == pytest.approx(-2 * cyl(6.6, 3) - 2.47, abs=0.1)  # its volume is a little off beside the round
        finally:
            await c.call("close_document", save=False)

        await ring()
        try:
            await outline(c, {"type": "circle", "center": [0, 0], "radius": 15}, on="plane:Front")
            await c.call("extrude", depth=60, merge=False)
            before = await bodies()
            for args in ({"size": "Ø6.6", "fastener": "drill"}, {"size": "M6", "kind": "tapped"}):
                assert "into another body, which begins at 5.00 mm" in await c.fails("hole", positions=[[0, 20, 15]], end="up_to_next", **args)
            assert await bodies() == before
        finally:
            await c.call("close_document", save=False)

        await ring()
        await imported(c)
        try:
            seams = [e for e in (await c.call("list_edges"))["edges"] if e["type"] == "line"]
            assert len(seams) == 4  # two in the bore and two outside, in line
            at = [20 * u / math.hypot(*seams[0]["mid"][:2]) for u in seams[0]["mid"][:2]]
            out = await c.call("hole", size="M6", kind="tapped", positions=[[*at, 15]], end="up_to_next")
            assert "blind and 5.22 mm deep" in out["note"] and "rebuild" not in out
            whole = await volume(c)
            out = await c.call("edit_feature", feature=out["feature"], depth=8)
            assert out["volume_mm3"] == whole and "The thread stays 5.21 mm deep" in out["note"] and "warning" not in out
            await c.call("edit_feature", feature=out["feature"], depth=5.22)
            out = await c.call("edit_feature", feature=out["feature"], size="M10")
            assert "came out of the body before" in out["warning"]
            out = await c.call("edit_feature", feature=out["feature"], depth=5.62, thread_depth=5.62)  # 20 - sqrt(15^2 - 4.25^2) = 5.615
            assert "warning" not in out and "note" not in out
            assert [h["through"] for h in (await c.call("recognize_features", kinds=["holes"]))["holes"] if h["diameter"] == 8.5] == [True]
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_floors_under_points_and_grooves(tmp_path: Path):
    """What is left under the point of a drill, a V groove and the corners of a square pocket in a round bar, before and after a STEP
    file, in which the cones come in halves."""

    async def body(c: Session):
        only = {"corner_depth_r": 1000, "hole_depth_d": 1000}

        async def thin(limit: float) -> list[tuple[float, str]]:
            machined = await c.call("dfm_check", process="machined", limits={**only, "wall": limit})
            printed = await c.call("dfm_check", process="printed", limits={"overhang_deg": 0, "wall": limit})
            rows = [sorted((f["value"], f["at"]) for f in out["findings"] if f["rule"] == "wall") for out in (machined, printed)]
            assert rows[0] == rows[1] and "wall" not in machined.get("incomplete", []) and printed["ok"] is (rows[1] == [])
            return rows[0]

        await c.call("new_document", kind="part")
        await block(c, 60, 40, 20)
        await c.call("hole", size="Ø10", fastener="drill", positions=[[0, 20, 0]], depth=16.6)
        left = 20 - 16.6 - 5 / math.tan(math.radians(59))
        try:
            for from_step in (False, True):
                if from_step:
                    await imported(c)
                ((value, at),) = await thin(1.0)
                assert value == pytest.approx(left, abs=2e-3) and [float(x) for x in at.removeprefix("face@").split(",")] == pytest.approx([0, left, 0], abs=2e-3)
                assert await thin(0.3) == []
        finally:
            await c.call("close_document", save=False)

        await c.call("new_document", kind="part")
        try:
            await block(c, 60, 40, 20)
            await outline(c, {"type": "polyline", "closed": True, "points": [[-19.6, 20, 20], [19.6, 20, 20], [0, 0.4, 20]]}, on="face@0,10,20", coords="model")
            await c.call("extrude", cut=True, end="through_all")
            ((value, at),) = await thin(1.0)
            assert value == pytest.approx(0.4, abs=2e-3) and at.startswith("edge@0,0.4,")
        finally:
            await c.call("close_document", save=False)

        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "circle", "center": [0, 0], "radius": 10})
            await c.call("extrude", depth=20)
            await outline(c, {"type": "rectangle", "corner1": [-6.5, 20, -6.5], "corner2": [6.5, 20, 6.5]}, on="face@0,20,0", coords="model")
            await c.call("extrude", cut=True, depth=10)
            assert [value for value, _ in await thin(1.0)] == pytest.approx([10 - 6.5 * math.sqrt(2)] * 4, abs=2e-3)
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_webs_between_points_and_grooves(tmp_path: Path):
    """What is left between two drills that come from both sides, two V grooves back to back, grooves that cross, and square openings
    corner to corner, natively and from a STEP file; a plate full of openings is measured to the end."""

    async def body(c: Session):
        only = {"corner_depth_r": 1000, "hole_depth_d": 1000}

        async def thin(limit: float) -> list[tuple[float, str]]:
            machined = await c.call("dfm_check", process="machined", limits={**only, "wall": limit})
            printed = await c.call("dfm_check", process="printed", limits={"overhang_deg": 0, "wall": limit})
            rows = [sorted((f["value"], f["at"]) for f in out["findings"] if f["rule"] == "wall") for out in (machined, printed)]
            assert rows[0] == rows[1] and "wall" not in machined.get("incomplete", []) and printed["ok"] is (rows[1] == [])
            return rows[0]

        async def groove(on: str, *points: list[float]) -> None:
            await outline(c, {"type": "polyline", "closed": True, "points": list(points)}, on=on, coords="model")
            await c.call("extrude", cut=True, end="through_all")

        await c.call("new_document", kind="part")
        try:
            await block(c, 60, 40, 30)
            tip = 5 / math.tan(math.radians(59))
            for y in (30, 0):  # 5 are left between the two points
                await c.call("hole", size="Ø10", fastener="drill", positions=[[0, y, 0]], depth=(30 - 5) / 2 - tip)
            for from_step in (False, True):
                if from_step:
                    await imported(c)
                ((value, at),) = await thin(6)
                assert value == pytest.approx(5, abs=2e-3) and [float(x) for x in at.removeprefix("face@").split(",")] == pytest.approx([0, 12.5 if at.split(",")[1].startswith("12") else 17.5, 0], abs=2e-3)
                assert await thin(4) == []
        finally:
            await c.call("close_document", save=False)

        await c.call("new_document", kind="part")
        try:
            await block(c, 60, 40, 5)
            await groove("face@25,2.5,20", [-2, 0, 20], [2, 0, 20], [0, 2, 20])
            await groove("face@25,2.5,20", [-2.6, 5, 20], [2.6, 5, 20], [0, 2.4, 20])
            ((value, at),) = await thin(1)
            assert value == pytest.approx(0.4, abs=2e-3) and at.startswith("edge@0,2")
        finally:
            await c.call("close_document", save=False)

        await c.call("new_document", kind="part")
        try:  # the grooves are nearest where they cross, at x 11 and z 7, and there alone
            await block(c, 200, 200, 5)
            await groove("face@50,2.5,100", [9, 0, 100], [13, 0, 100], [11, 2, 100])
            await groove("face@100,2.5,50", [100, 5, 4.4], [100, 5, 9.6], [100, 2.4, 7])
            for from_step in (False, True):
                if from_step:
                    await imported(c)
                ((value, at),) = await thin(1)
                assert value == pytest.approx(0.4, abs=2e-3) and [at.split(",")[0], at.split(",")[2]] == ["edge@11", "7"]
        finally:
            await c.call("close_document", save=False)

        await c.call("new_document", kind="part")
        try:
            await block(c, 60, 60, 20)
            await outline(c, *({"type": "rectangle", "corner1": [a, 20, a], "corner2": [b, 20, b]} for a, b in ((-20, 0), (0.3, 20))), on="face@25,20,-25", coords="model")
            await c.call("extrude", cut=True, end="through_all")
            ((value, _),) = await thin(1)
            assert value == pytest.approx(0.3 * math.sqrt(2), abs=2e-3)
        finally:
            await c.call("close_document", save=False)

        for corners in ({"type": "rounded_rectangle", "corner1": [-10, 10, -6], "corner2": [10, 10, 6], "radius": 0.5},
                        {"type": "polyline", "closed": True, "points": [[x, 10, z] for x, z in ((9.5, 6), (-9.5, 6), (-10, 5.5), (-10, -5.5), (-9.5, -6), (9.5, -6), (10, -5.5), (10, 5.5))]}):
            await c.call("new_document", kind="part")
            try:  # the foot of a boss is an inside edge all round: from one side of its corner to the other is no wall
                await block(c, 60, 40, 10)
                await outline(c, corners, on="face@25,10,15", coords="model")
                await c.call("extrude", depth=8)
                assert await thin(1) == []
                await imported(c)
                assert await thin(1) == []
            finally:
                await c.call("close_document", save=False)

        await c.call("new_document", kind="part")
        try:  # 144 openings of 8 with 4 between them: 576 inside edges. A sketch of all of them takes a minute
            await block(c, 160, 160, 6)
            await outline(c, *({"type": "center_rectangle", "center": [x * 12 - 66, 6, -66], "size": [8, 8]} for x in range(12)), on="face@78,6,78", coords="model")
            row = await c.call("extrude", cut=True, end="through_all")
            out = await c.call("linear_pattern", features=[row["feature"]], direction="plane:Front", count=12, spacing=12)
            assert out["volume_mm3"] == pytest.approx(160 * 160 * 6 - 144 * 8 * 8 * 6)
            out = await c.call("dfm_check", process="printed", limits={"overhang_deg": 0, "wall": 3})
            assert out["ok"] is True and "incomplete" not in out and out["checked"]["wall"]["tightest"]["value"] == pytest.approx(4, abs=1e-3)
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_thin_walls_and_what_no_tool_reaches(tmp_path: Path):
    """Walls of 1.5 and 10 and a floor of 2 round a pocket, measured by rays; the undercut of a closed T-slot; a hole square to a
    slope, which takes a set-up of its own."""

    async def body(c: Session):
        only = {"corner_depth_r": 1000, "hole_depth_d": 1000}
        sharp = [("corner_depth_r", 0)] * 4  # the corners of a square pocket, which no cutter makes whatever the limit
        of = lambda out, rule: [f for f in out["findings"] if f["rule"] == rule]  # noqa: E731
        await c.call("new_document", kind="part")
        try:
            await block(c, 100, 60, 20)
            await outline(c, {"type": "rectangle", "corner1": [-48.5, 20, 20], "corner2": [48.5, 20, -20]}, on="face@0,20,0", coords="model")
            await c.call("extrude", cut=True, depth=18)
            out = await c.call("dfm_check", process="machined", limits={**only, "wall": 1.0}, reach=True)
            assert [(f["rule"], f["value"]) for f in out["findings"]] == sharp and out["checked"]["wall"]["tightest"]["value"] == pytest.approx(1.5, abs=1e-3)
            assert [s["tool_from"] for s in next(iter(out["set_ups"].values()))] == ["+y", "-y"]
            assert 1000 < out["sampled"]["rays"] <= 20000 and out["sampled"]["share_with_a_wall_behind"] > 0.95
            for limit, values in ((1.8, [1.5, 1.5]), (2.1, [1.5, 1.5, 2]), (10.1, [1.5, 1.5, 2, 10, 10])):
                out = await c.call("dfm_check", process="machined", limits={**only, "wall": limit})
                assert sorted(f["value"] for f in of(out, "wall")) == pytest.approx(values, abs=1e-3) and out["ok"] is False
                assert len(out["findings"]) == len(values) + len(sharp)
            thin = next(f for f in of(out, "wall") if f["value"] < 1.6)
            assert (await c.call("measure", refs=[thin["at"]]))["area_mm2"] in (pytest.approx(60 * 20), pytest.approx(40 * 18))
            assert len((await c.call("dfm_check", process="printed", up="+y", limits={"wall": 1.8}))["findings"]) == 2
        finally:
            await c.call("close_document", save=False)

        await c.call("new_document", kind="part")
        try:
            await block(c, 60, 60, 20)
            await outline(c, {"type": "rectangle", "corner1": [-5, 20, -25], "corner2": [5, 20, 25]}, on="face@20,20,0", coords="model")
            await c.call("extrude", cut=True, depth=14)
            assert [(f["rule"], f["value"]) for f in (await c.call("dfm_check", process="machined", limits=only, reach=True))["findings"]] == sharp
            for x in (5, -5):
                await outline(c, {"type": "rectangle", "corner1": [x, 6, -25], "corner2": [x, 12, 25]}, on=f"face@{x},10,0", coords="model")
                await c.call("extrude", cut=True, depth=10)
            out = await c.call("dfm_check", process="machined", limits=only, reach=True)
            hidden = of(out, "reach")
            whole = [round(f["value"], 1) for f in hidden if f["what"].startswith("100%")]
            assert out["ok"] is False and whole.count(300) == 2 and whole.count(500) >= 2  # the far walls and the ceilings
            # with the floor left and right of the opening, and both ends there
            assert sum(f["value"] for f in hidden) == pytest.approx(2 * 300 + 4 * 500 + 4 * 60, rel=0.05)

            await c.call("chamfer", distance=8, edges=["edge@30,20,0"])
            await c.call("hole", size="Ø5", positions=[[26, 16, 27]], depth=6)
            out = await c.call("dfm_check", process="machined", limits=only, reach=True)
            assert len(of(out, "reach")) == len(hidden) and "0.7071,0.7071,0" in [s["tool_from"] for s in next(iter(out["set_ups"].values()))]
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_a_moulded_part(tmp_path: Path):
    """A plate of 2 with a block of 10 on it, all with 2 degrees of draft: it comes out of the mould, and its thick place is named;
    a wall without draft and a hole across are found by draft_check."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await block(c, 80, 60, 2, draft=2)
            await outline(c, {"type": "center_rectangle", "center": [0, 2, 0], "size": [24, 16]}, on="face@30,2,0", coords="model")
            await c.call("extrude", depth=10, draft=2)
            out = await c.call("dfm_check", process="moulded", pull="y")
            assert out["ok"] is True and out["pull"] == [0, 1, 0] and [(f["rule"], f["severity"]) for f in out["findings"]] == [("wall_ratio", "warn")]
            assert out["findings"][0]["value"] == pytest.approx(6, abs=1e-3) and out["walls_mm"]["usual"] == pytest.approx(2, abs=1e-3)
            strict = await c.call("dfm_check", process="moulded", limits={"draft_deg": 3, "wall": 2.5, "wall_ratio": 7})
            assert strict["ok"] is False and strict["pull"] == [0, 1, 0]
            assert sorted((f["rule"], f["value"]) for f in strict["findings"]) == [("draft_deg", pytest.approx(2, abs=1e-3))] * 8 + [("wall", pytest.approx(2, abs=1e-3))]
            await outline(c, {"type": "circle", "center": [0, 7, 0], "radius": 2}, on="plane:Right", coords="model")
            await c.call("extrude", cut=True, end="through_all_both")
            across = await c.call("dfm_check", process="moulded", pull="y")
            assert across["ok"] is False and "undercut" in {f["rule"] for f in across["findings"]} and "slide" in across["advice"]["undercut"]
            await c.fails("dfm_check", process="moulded", stock=[1, 1, 1])
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)
