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
            assert not [f for f in (await c.call("list_features"))["features"] if f.get("error")]
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_fillets_and_pockets_of_an_import_become_features(tmp_path: Path):
    """A rounded corner, a plain pocket, one with a fillet round its floor and a window come back as features; a new radius and a
    new depth then change the volume by what was reckoned; a pocket with a hole in its floor stays."""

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

            out = await c.call("convert_to_features", faces=["face@-40,14,-22", "face@0,12,-22", "face@50,15,-22", "face@-20,10,12"], what="pockets")
            assert [r["was"] for r in out["converted"]] == ["pocket 30 x 16 R3, 6 deep", "pocket 30 x 16 R3, 8 deep", "pocket 30 x 15, through"]
            assert ["hole in it" in s["why"] for s in out["skipped"]] == [True] and out["not_converted"] == {"pockets": 1}
            assert out["volume_change_mm3"] == pytest.approx(0, abs=0.03) and len(out["converted"][1]["features"]) == 2  # the cut and its fillet
            deeper = await c.call("edit_feature", feature=out["converted"][0]["features"][0], depth=9)
            assert deeper["volume_mm3"] - v == pytest.approx(-3 * (30 * 16 - (4 - math.pi) * 9), abs=0.05)
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_thin_walls_and_what_no_tool_reaches(tmp_path: Path):
    """Walls of 1.5 and 10 and a floor of 2 round a pocket, measured by rays; the undercut of a closed T-slot; a hole square to a
    slope, which takes a set-up of its own."""

    async def body(c: Session):
        only = {"corner_depth_r": 1000, "hole_depth_d": 1000}
        await c.call("new_document", kind="part")
        try:
            await block(c, 100, 60, 20)
            await outline(c, {"type": "rectangle", "corner1": [-48.5, 20, 20], "corner2": [48.5, 20, -20]}, on="face@0,20,0", coords="model")
            await c.call("extrude", cut=True, depth=18)
            out = await c.call("dfm_check", process="machined", limits={**only, "wall": 1.0}, reach=True)
            assert out["ok"] is True and out["findings"] == [] and out["checked"]["wall"]["tightest"]["value"] == pytest.approx(1.5, abs=1e-3)
            assert [s["tool_from"] for s in next(iter(out["set_ups"].values()))] == ["+y", "-y"]
            assert 1000 < out["sampled"]["rays"] <= 20000 and out["sampled"]["share_with_a_wall_behind"] > 0.95
            for limit, values in ((1.8, [1.5, 1.5]), (2.1, [1.5, 1.5, 2]), (10.1, [1.5, 1.5, 2, 10, 10])):
                out = await c.call("dfm_check", process="machined", limits={**only, "wall": limit})
                assert sorted(f["value"] for f in out["findings"]) == pytest.approx(values, abs=1e-3) and out["ok"] is False
            thin = next(f for f in out["findings"] if f["value"] < 1.6)
            assert (await c.call("measure", refs=[thin["at"]]))["area_mm2"] in (pytest.approx(60 * 20), pytest.approx(40 * 18))
            assert len((await c.call("dfm_check", process="printed", up="+y", limits={"wall": 1.8}))["findings"]) == 2
        finally:
            await c.call("close_document", save=False)

        await c.call("new_document", kind="part")
        try:
            await block(c, 60, 60, 20)
            await outline(c, {"type": "rectangle", "corner1": [-5, 20, -25], "corner2": [5, 20, 25]}, on="face@20,20,0", coords="model")
            await c.call("extrude", cut=True, depth=14)
            assert (await c.call("dfm_check", process="machined", limits=only, reach=True))["ok"] is True
            for x in (5, -5):
                await outline(c, {"type": "rectangle", "corner1": [x, 6, -25], "corner2": [x, 12, 25]}, on=f"face@{x},10,0", coords="model")
                await c.call("extrude", cut=True, depth=10)
            out = await c.call("dfm_check", process="machined", limits=only, reach=True)
            hidden = [f for f in out["findings"] if f["rule"] == "reach"]
            whole = [round(f["value"], 1) for f in hidden if f["what"].startswith("100%")]
            assert out["ok"] is False and whole.count(300) == 2 and whole.count(500) >= 2  # the far walls and the ceilings
            # with the floor left and right of the opening, and both ends there
            assert sum(f["value"] for f in hidden) == pytest.approx(2 * 300 + 4 * 500 + 4 * 60, rel=0.05)

            await c.call("chamfer", distance=8, edges=["edge@30,20,0"])
            await c.call("hole", size="Ø5", positions=[[26, 16, 27]], depth=6)
            out = await c.call("dfm_check", process="machined", limits=only, reach=True)
            assert len([f for f in out["findings"] if f["rule"] == "reach"]) == len(hidden) and "0.7071,0.7071,0" in [s["tool_from"] for s in next(iter(out["set_ups"].values()))]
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
