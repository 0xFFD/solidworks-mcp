"""Draft, moulds, tank volumes, curves and surfaces against a real SolidWorks: the numbers they give, worked out by hand, and
that a refused call leaves the model as it was. Run with: pytest -m integration tests/test_integration_surface.py"""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest
import step_files as sf
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()


async def outline(c: Session, *entities: dict, on: str = "plane:Top") -> str:
    """A finished sketch with the given entities; returns its name."""
    name = (await c.call("start_sketch", on=on))["sketch"]
    await c.call("sketch", entities=list(entities))
    await c.call("finish_sketch")
    return name


async def block(c: Session, x: float, z: float, y: float, **args) -> dict:
    """A block x by z on the Top plane, y high, centred on the origin."""
    await outline(c, {"type": "center_rectangle", "center": [0, 0], "size": [x, z]})
    return await c.call("extrude", depth=y, **args)


async def tree(c: Session) -> list[str]:
    return [f["name"] for f in (await c.call("list_features"))["features"]]


async def solids(c: Session) -> dict[str, float]:
    return {b["name"]: b["volume_mm3"] for b in (await c.call("list_bodies"))["bodies"]}


def line(a: list[float], b: list[float]) -> dict:
    return {"type": "line", "from": a, "to": b}


async def stepped(c: Session) -> float:
    """60 x 40, 20 high for x < 0 and 10 for x > 0, with a through hole of 10 and a pocket 6 x 6 x 5; returns its volume."""
    await block(c, 60, 40, 20)
    await outline(c, {"type": "rectangle", "corner1": [0, 10], "corner2": [40, 30]}, on="plane:Front")
    await c.call("extrude", end="through_all_both", cut=True)
    await outline(c, {"type": "circle", "center": [-20, 0], "radius": 5}, on="face@-20,20,10")
    await c.call("extrude", end="through_all", cut=True)
    await outline(c, {"type": "center_rectangle", "center": [-6, 0], "size": [6, 6]}, on="face@-20,20,15")
    await c.call("extrude", depth=5, cut=True)
    return 36000 - 500 * math.pi - 180


def test_draft_and_undercuts(tmp_path: Path):
    """What each pull direction can form of a block with a cross hole, of a drafted boss and of a stepped part."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await block(c, 60, 40, 20)
            await outline(c, {"type": "circle", "center": [0, 10], "radius": 4}, on="plane:Front")
            await c.call("extrude", end="through_all_both", cut=True)
            before = await tree(c)
            out = await c.call("draft_check", pull="plane:Top")
            assert not out["ok"] and out["pull"] == [0, 1, 0]
            (bore,) = out["undercuts"]
            assert bore["area_mm2"] == pytest.approx(math.pi * 8 * 40, abs=0.2)
            assert sorted(f["area_mm2"] for f in out["no_draft"]) == pytest.approx([800, 800, 1200 - 16 * math.pi, 1200 - 16 * math.pi], abs=0.2)
            best = await c.call("draft_check")
            assert best["pull"] == [0, 0, 1] and not best["undercuts"]
            assert [d["undercut_area_mm2"] > 0 for d in best["directions"]] == [True, True, False]
            for shrinkage in (0, 2):  # the bore is named where it is, not where the scaled part had it
                msg = await c.fails("mould_split", parting_plane="plane:Top", parting="auto", shrinkage=shrinkage)
                assert "undercuts" in msg and await tree(c) == before
                x, y = map(float, re.search(r"face@([-\d.]+),([-\d.]+),", msg).groups())
                assert math.hypot(x, y - 10) == pytest.approx(4, abs=1e-3)
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "center_rectangle", "center": [0, 0], "size": [40, 40]})
            await c.call("extrude", depth=10, draft=5)
            out = await c.call("draft_check", pull="y", min_draft=3)
            assert out["ok"] and not out["both_halves"]
            low = (await c.call("draft_check", pull="y", min_draft=6))["low_draft"]
            assert len(low) == 4 and all(f["draft_deg"] == pytest.approx(5, abs=0.01) for f in low)
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await stepped(c)
            out = await c.call("draft_check", pull="y")
            assert not out["undercuts"] and not out["both_halves"]
            assert {f["area_mm2"] for f in out["no_draft"]} >= {800.0, 400.0}  # the ends, and the step that only one half reaches
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_mould_parted_along_the_part(tmp_path: Path):
    """The parting line of a stepped part with a hole and a pocket, of an L, and of a cylinder lying across the pull."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            part = await stepped(c)
            out = await c.call("mould_split", parting_plane="plane:Top", parting="auto", walls="core", above=50, below=20)
            # above the part the cavity is a block 100 x 80 that starts at 20 for x < 0 and at 10 for x > 0, and fills the pocket
            assert out["cavity"]["volume_mm3"] == pytest.approx(280180, abs=0.5)
            assert out["core"]["volume_mm3"] == pytest.approx(560000 - 280180 - part, abs=0.5)
            assert out["parting"]["edges"] == 8 and len(out["parting"]["shut_offs"]) == 1
            assert (await solids(c))[out["part"]] == pytest.approx(part) and len(await solids(c)) == 3  # the part is still there, whole
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "polyline", "points": [[-30, -30], [30, -30], [30, 0], [0, 0], [0, 30], [-30, 30]], "closed": True})
            await c.call("extrude", depth=20)
            out = await c.call("mould_split", parting_plane="plane:Top", parting="auto", walls="core", above=40, below=20)
            assert out["cavity"]["volume_mm3"] == pytest.approx(200000) and out["core"]["volume_mm3"] == pytest.approx(346000)
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "circle", "center": [0, 0], "radius": 10}, on="plane:Right")
            await c.call("extrude", depth=60, end="midplane")
            name = next(iter(await solids(c)))
            out = await c.call("draft_check", pull="y")
            assert len(out["both_halves"]) == 1 and not out["undercuts"]
            out = await c.call("mould_split", parting_plane="plane:Top", parting="auto", margin=20, above=20, below=20)
            # the parting line runs along the cylinder and straight across its flat ends
            each = 100 * 60 * 20 - math.pi * 50 * 60
            assert out["cavity"]["volume_mm3"] == pytest.approx(each, rel=1e-4)
            assert out["core"]["volume_mm3"] == pytest.approx(each, rel=1e-4)
            name = out["part"]  # moving it out of the way of the split can rename it
            assert (await solids(c))[name] == pytest.approx(math.pi * 100 * 60) and len(await solids(c)) == 3
            # on a plane through the axis the halves come apart; 5 mm higher the core holds the cylinder behind an opening that is narrower
            out = await c.call("mould_split", parting_plane="plane:Top", part=f"body:{name}", above=20, below=20)
            assert out["parting"]["opens"].startswith("yes") and "warning" not in out
            higher = (await c.call("ref_plane", mode="offset", refs=["plane:Top"], distance=5))["feature"]
            out = await c.call("mould_split", parting_plane=f"plane:{higher}", part=f"body:{name}", above=20, below=20)
            assert out["parting"]["opens"] == "no" and "the core catches at face@" in out["warning"] and "cavity" not in out["warning"]
            below = 100 * math.pi - (100 * math.acos(0.5) - 5 * math.sqrt(75))  # of the circle
            assert out["core"]["volume_mm3"] == pytest.approx(100 * 60 * 20 - below * 60)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_what_a_tank_holds(tmp_path: Path):
    """A box of 46 x 46 inside, open at the top: up to a level, brim-full, with a baffle, and with a hole in its wall."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await block(c, 50, 50, 30)
            await c.call("shell", thickness=2, remove_faces=["face@0,30,0"])
            before = await tree(c)
            out = await c.call("cavity_volume", level=20, density=800)
            assert out["volume_mm3"] == pytest.approx(38088) and out["litres"] == pytest.approx(0.038088)
            assert out["centroid_mm"] == pytest.approx([0, 11, 0], abs=1e-3) and out["mass_kg"] == pytest.approx(0.0304704, abs=1e-6)  # given to the milligram
            out = await c.call("cavity_volume")
            assert out["level_mm"] == 30 and out["volume_mm3"] == pytest.approx(46 * 46 * 28)
            assert await tree(c) == before
            await outline(c, {"type": "center_rectangle", "center": [0, 0], "size": [2, 46]}, on="face@0,2,0")
            await c.call("extrude", depth=20)  # a baffle, up to 22
            out = await c.call("cavity_volume", level=10)
            assert [r["volume_mm3"] for r in out["regions"]] == pytest.approx([22 * 46 * 8] * 2)
            await outline(c, {"type": "circle", "center": [0, 8], "radius": 2}, on="face@25,10,10")
            await c.call("extrude", depth=2, cut=True)  # from outside into one room, its lowest point 6 up
            out = await c.call("cavity_volume", level=10)
            assert "regions" not in out and out["volume_mm3"] == pytest.approx(22 * 46 * 8)
            assert "open below" in out["note"] and "4048.0 mm3 up to 6 mm" in out["note"]
            assert "run" in await c.fails("cavity_volume", level=25)
            await outline(c, {"type": "center_rectangle", "center": [60, 0], "size": [2, 2]})
            await c.call("extrude", depth=1000, merge=False)  # a post beside it, against which the tank is shallow
            out = await c.call("cavity_volume")  # the room without the hole, up to the top of the baffle
            assert out["level_mm"] == 22 and out["volume_mm3"] == pytest.approx(22 * 46 * 20)
            assert "holds most" in out["note"] and "4048.0 mm3 up to 6 mm" in out["note"]
            out = await c.call("cavity_volume", level=10, create=True)
            assert (await solids(c))[out["bodies"][0].removeprefix("body:")] == pytest.approx(22 * 46 * 8)
        finally:
            await c.call("close_document")
        # a box and its lid in an assembly, away from the origin: closed all round
        for name, high in (("box", 30), ("lid", 4)):
            await c.call("new_document", kind="part")
            await block(c, 50, 50, high)
            if name == "box":
                await c.call("shell", thickness=2, remove_faces=["face@0,30,0"])
            await c.call("save_document", path=f"{name}.sldprt")
            await c.call("close_document")
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="box.sldprt", position=[100, 0, 0])
            await c.call("insert_component", path="lid.sldprt", position=[100, 30, 0])
            out = await c.call("cavity_volume")
            assert out["volume_mm3"] == pytest.approx(46 * 46 * 28) and "Closed all round" in out["note"]
            out = await c.call("cavity_volume", level=20)
            assert out["volume_mm3"] == pytest.approx(38088) and out["centroid_mm"] == pytest.approx([100, 11, 0], abs=1e-3)
            for up in (0, 50):  # a level at the underside of the lid, also while an exploded view shows the lid 50 mm higher
                if up:
                    await c.call("exploded_view", steps=[{"components": ["lid-1"], "direction": "y", "distance": up}])
                out = await c.call("cavity_volume", level=f"face@lid-1/100,{30 + up},0")
                assert out["level_mm"] == 30 and out["volume_mm3"] == pytest.approx(46 * 46 * 28)
            out = await c.call("cavity_volume")
            assert out["volume_mm3"] == pytest.approx(46 * 46 * 28) and out["level_mm"] == 30 and "Closed all round" in out["note"]
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def assert_square(out: dict, at: list[float], way: list[float]) -> None:
    """A plane through a point, square to a direction (either way round)."""
    plane = out["plane"]
    assert plane["origin_mm"] == pytest.approx(at, abs=1e-3)
    assert [abs(c) for c in plane["normal"]] == pytest.approx([abs(c) for c in way], abs=1e-3)


def test_curves_as_paths(tmp_path: Path):
    """Curves through points, on a cylinder and along edges, with their lengths, and swept."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            out = await c.call("curve", kind="points", points=[[0, 0, 0], [0, 0, 20], [0, 0, 40]])
            assert out["length_mm"] == pytest.approx(40) and [out["start_mm"], out["end_mm"]] == [[0, 0, 0], [0, 0, 40]]
            rod = await c.call("sweep", path=out["use_as"], circular_diameter=4)
            assert rod["volume_mm3"] == pytest.approx(math.pi * 4 * 40, rel=1e-4)
            (tmp_path / "ring.txt").write_text("x,y,z\n0,100,0\n10,100,0\n10,110,0\n0,110,0\n0,100,0\n")
            assert (await c.call("curve", kind="points", file="ring.txt"))["closed"]
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "circle", "center": [0, 0], "radius": 20})
            await c.call("extrude", depth=60)
            sk = await outline(c, line([-10, 30], [10, 30]), on="plane:Front")
            out = await c.call("curve", kind="projected", sketch=sk, faces=["face@0,50,20"])
            assert out["length_mm"] == pytest.approx(40 * math.asin(0.5), abs=1e-3)
            assert_square(await c.call("ref_plane", mode="normal_to_curve", refs=[out["use_as"]]), out["start_mm"], [math.cos(math.pi / 6), 0, 0.5])
            groove = await c.call("sweep", path=out["use_as"], circular_diameter=3, cut=True)
            assert groove["volume_mm3"] < 24000 * math.pi - 60
            await outline(c, line([90, 30], [110, 30]), on="plane:Front")
            before = await tree(c)
            assert "land on the faces" in await c.fails("curve", kind="projected", faces=["face@0,50,20"])
            assert await tree(c) == before
            await block(c, 40, 30, 80, merge=False)
            out = await c.call("curve", kind="composite", refs=["edge@0,80,15", "edge@20,80,0"])
            assert out["length_mm"] == pytest.approx(70) and out["pieces"] == 2
            assert_square(await c.call("ref_plane", mode="normal_to_curve", refs=[out["use_as"]]), out["start_mm"], [1, 0, 0] if out["start_mm"][0] < 0 else [0, 0, 1])
            for at, way in (([-20, 80, 15], [1, 0, 0]), ([20, 80, -15], [0, 0, 1])):  # square to the piece that ends there
                assert_square(await c.call("ref_plane", mode="normal_to_curve", refs=[out["use_as"], "vertex@" + ",".join(map(str, at))]), at, way)
            await outline(c, {"type": "circle", "center": [100, 0], "radius": 10})
            turns = await c.call("helix", pitch=5, revolutions=4)
            assert_square(await c.call("ref_plane", mode="normal_to_curve", refs=[turns["feature"]]), turns["start_point"], turns["start_tangent"])
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_more_surfaces(tmp_path: Path):
    """Sheets untrimmed, extended, ruled, swept and stretched over a net, with their areas, and a face put on a skin."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await outline(c, {"type": "center_rectangle", "center": [0, 0], "size": [40, 30]}, {"type": "circle", "center": [0, 0], "radius": 5},
                          {"type": "circle", "center": [12, 0], "radius": 3}, {"type": "center_rectangle", "center": [-12, 0], "size": [6, 4]})
            await c.call("surface", kind="planar")
            before = await tree(c)
            assert "not on the outer rim" in await c.fails("surface", kind="untrim", edges=["edge@20,0,0"])
            assert "edge@20,0,0 is still an edge" in await c.fails("surface", kind="untrim", edges=["edge@20,0,0", "edge@15,0,0"])
            assert await tree(c) == before
            await c.call("surface", kind="untrim", edges=["edge@15,0,0"])  # below, one side of a square hole stands for all four
            assert (await c.call("surface", kind="untrim", edges=["edge@-12,0,2"]))["area_mm2"] == pytest.approx(1200 - 25 * math.pi, abs=1e-3)
            sheet = (await c.call("list_bodies"))["surfaces"][0]["name"]
            out = await c.call("surface", kind="untrim", body=f"body:{sheet}")
            assert out["area_mm2"] == pytest.approx(1200)
            before = await tree(c)
            assert "holes inside" in await c.fails("surface", kind="untrim", body=out["body"])
            assert await tree(c) == before
            assert (await c.call("surface", kind="extend", edges=["edge@20,0,0"], distance=10))["area_mm2"] == pytest.approx(1500)
            assert (await c.call("surface", kind="ruled", edges=["edge@30,0,0"], distance=10))["area_mm2"] == pytest.approx(300)
            assert any(f["area_mm2"] == pytest.approx(1500) for f in (await c.call("list_faces"))["faces"])  # faces of sheets are listed too
            path = await outline(c, {"type": "arc", "center": [0, 50], "start": [0, 0], "end": [50, 50]}, on="plane:Right")
            across = await outline(c, line([-10, 0], [10, 0]), on="plane:Front")
            assert (await c.call("surface", kind="sweep", profiles=[across], path=path))["area_mm2"] == pytest.approx(500 * math.pi, abs=0.01)
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await block(c, 60, 40, 20)
            assert "belongs to a solid" in await c.fails("surface", kind="extend", edges=["edge@30,20,0"], distance=5)
            assert "delete_faces takes holes out" in await c.fails("surface", kind="untrim", edges=["edge@30,20,0"])
            net = await c.call("surface", kind="boundary", profiles=["edge@0,20,20", "edge@0,20,-20"], profiles2=["edge@30,20,0", "edge@-30,20,0"])
            assert net["area_mm2"] == pytest.approx(2400)
            before = await tree(c)
            assert "reach past" in await c.fails("replace_face", faces=["face@0,20,0"], surface=net["body"])
            assert await tree(c) == before
            await c.call("feature_action", action="delete", features=[net["feature"]])
            r = math.hypot(40, 80)  # an arc through (40, 15) about (0, -65)
            await outline(c, {"type": "arc", "center": [0, -65], "start": [40, 15], "end": [-40, 15]}, on="plane:Front")
            skin = (await c.call("surface", kind="extrude", depth=60))["surfaces"][0]
            await c.call("move_body", bodies=[f"body:{skin}"], translate=[0, 0, -30])
            skin = (await c.call("list_bodies"))["surfaces"][0]["name"]
            out = await c.call("replace_face", faces=["face@0,20,0"], surface=f"body:{skin}")
            under = 30 * math.sqrt(r**2 - 900) + r**2 * math.asin(30 / r) - 65 * 60  # area below the arc, 60 wide
            assert out["volume_mm3"] == pytest.approx(under * 40, rel=1e-6)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_a_tray_is_formed_round_a_part(tmp_path: Path):
    """A block 30 x 20 pressed 10 mm through a sheet 2 mm thick, with a gap and a wall, to either side, and only cut through it."""
    a, b, sheet = 30, 20, 100 * 80 * 2

    def cup(gap: float, wall: float, deep: float) -> float:
        """The volume of the sheet with a cup of that depth below it."""
        inner, outer = (a + 2 * gap) * (b + 2 * gap), (a + 2 * gap + 2 * wall) * (b + 2 * gap + 2 * wall)
        return sheet - inner * 2 + outer * (deep + gap + wall) - inner * (deep + gap)

    sf.write(tmp_path / "sheet.step", sf.box(100, 80, 2))

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            tray = (await block(c, 100, 80, 2))["feature"]
            on = (await c.call("ref_plane", mode="offset", refs=["plane:Top"], distance=-10))["feature"]
            await outline(c, {"type": "center_rectangle", "center": [0, 0], "size": [a, b]}, on=f"plane:{on}")
            tool = (await c.call("extrude", depth=15, merge=False))["feature"]
            made = {"target": tray, "tool_face": "face@0,-10,0", "clearance": 1, "thickness": 2}
            before = await tree(c)
            assert "to stay inside its outline" in await c.fails("indent", **made | {"thickness": 30})  # its wall reaches 41 mm from the middle, the sheet 40
            assert "both sides of it" in await c.fails("indent", **made | {"tool_face": "face@15,-5,0"})
            assert "belongs to" in await c.fails("indent", **made | {"tool_face": "face@40,2,0"})
            assert "wall thickness" in await c.fails("indent", **made | {"thickness": 0})
            assert await tree(c) == before
            for face, deep, args in (("face@0,-10,0", 10, {}), ("face@0,5,0", 3, {}), ("face@0,-10,0", 10, {"clearance": 0, "thickness": 1.5})):
                out = await c.call("indent", **made | {"tool_face": face} | args)
                assert out["body_volume_mm3"] == pytest.approx(cup(args.get("clearance", 1), args.get("thickness", 2), deep)) and out["clearance_mm"] == args.get("clearance", 1)
                await c.call("feature_action", action="delete", features=[out["feature"]])
            out = await c.call("indent", target=tray, tool_face="face@0,-10,0", clearance=1, cut=True)
            assert out["body_volume_mm3"] == pytest.approx(sheet - 32 * 22 * 2) and set(out["dimensions"]) == {"clearance"}
            await c.call("feature_action", action="delete", features=[out["feature"]])
            out = await c.call("indent", **made)
            await c.call("set_dimensions", values={out["dimensions"]["clearance"]: 2, out["dimensions"]["thickness"]: 3})
            now = await solids(c)
            assert now[out["feature"]] == pytest.approx(cup(2, 3, 10)) and now[tool] == pytest.approx(a * b * 15)
            await c.call("delete_body", bodies=[out["tool"]])
            assert (await c.call("check_geometry"))["ok"] and list(await solids(c)) != [tool]
        finally:
            await c.call("close_document")
        await c.call("import_file", path="sheet.step")  # a body from a file keeps its name when it is formed
        try:
            (sheet_name,) = await solids(c)
            await outline(c, {"type": "center_rectangle", "center": [50, 40], "size": [a, b]}, on="plane:Front")
            await c.call("extrude", depth=15, start_offset=-10, merge=False)
            out = await c.call("indent", target=sheet_name, tool_face="face@50,40,-9.7", clearance=1, thickness=2)  # 0.3 mm inside the block
            assert out["body"] == f"body:{sheet_name}" and out["body_volume_mm3"] == pytest.approx(cup(1, 2, 10))
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_edits_that_only_move_holes(tmp_path: Path):
    """Equal holes that move inside a plate change neither its volume nor its size: a change all the same."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await block(c, 80, 60, 10)
            await outline(c, {"type": "circle", "center": [0, 0], "radius": 1}, on="face@20,10,20")
            hole = (await c.call("extrude", end="through_all", cut=True))["feature"]
            row = await c.call("driven_pattern", features=[hole], curve="edge@0,10,30", count=2, spacing=13)
            out = await c.call("edit_feature", feature=row["feature"], spacing=12)
            assert out["now"]["spacing"] == 12 and out["volume_mm3"] == pytest.approx(row["volume_mm3"]) and "note" not in out
            holes = [f["axis_point"][0] for f in (await c.call("list_faces"))["faces"] if f.get("hole")]
            assert sorted(map(abs, holes)) == pytest.approx([0, 12])
            assert "nothing has changed" in (await c.call("edit_feature", feature=row["feature"], spacing=12))["note"]
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_smooth_ends(tmp_path: Path):
    """Lofts and patches that go on from their neighbours without a crease: the angles left, and what cannot be asked for."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            plane = (await c.call("ref_plane", mode="offset", refs=["plane:Top"], distance=40))["feature"]

            async def rings(x: float) -> list[str]:
                return [await outline(c, {"type": "circle", "center": [x, 0], "radius": r}, on=on) for r, on in ((10, "plane:Top"), (20, f"plane:{plane}"))]

            cone = math.pi * 40 / 3 * (100 + 200 + 400)
            low, high = await rings(0)
            assert "normal" in await c.fails("loft", profiles=[low, high], start="tangent")  # a sketch has no walls round it
            assert "start_length" in await c.fails("loft", profiles=[low, high], start_length=2)
            assert "no ends" in await c.fails("loft", profiles=[low, high], closed=True, end="normal")
            before = await tree(c)
            out = await c.call("loft", profiles=[low, high], start="normal")
            assert out["start_angle_deg"] < 1 and out["volume_mm3"] < cone * 0.9  # upright at first, so thinner than the cone
            await c.call("feature_action", action="delete", features=[out["feature"]])
            assert await tree(c) == before[:-2]  # its sketches go with it
            low, high = await rings(0)
            out = await c.call("loft", profiles=[low, high], start="normal", end="normal")
            assert out["start_angle_deg"] < 1 and out["end_angle_deg"] < 1 and out["volume_mm3"] == pytest.approx(cone, rel=0.03)
            await c.call("feature_action", action="delete", features=[out["feature"]])
            low, high = await rings(0)
            out = await c.call("loft", profiles=[low, high])
            assert "start_angle_deg" not in out and out["volume_mm3"] == pytest.approx(cone, rel=1e-3)
            await outline(c, {"type": "circle", "center": [100, 0], "radius": 10})
            tube = await c.call("extrude", depth=20, reverse=True)
            top = await outline(c, {"type": "circle", "center": [100, 0], "radius": 20}, on=f"plane:{plane}")
            out = await c.call("loft", profiles=["face@100,0,0", top], start="tangent")
            assert out["start_angle_deg"] < 1 and out["volume_mm3"] - tube["volume_mm3"] < cone * 0.9
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            await block(c, 60, 60, 40)
            low, high = [await outline(c, {"type": "circle", "center": [0, 0], "radius": r}, on=on) for r, on in ((10, "face@20,40,20"), (20, "plane:Top"))]
            out = await c.call("loft", profiles=[low, high], cut=True, start="normal")
            assert out["start_angle_deg"] < 1 and cone * 0.7 < 144000 - out["volume_mm3"] < cone * 0.9
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            for a, b in (([20, 0], [0, 0]), ([-40, 20], [-60, 20])):  # flat strips 40 wide, 40 apart and 20 higher
                await outline(c, line(a, b), on="plane:Right")
                await c.call("surface", kind="extrude", depth=40)
            out = await c.call("surface", kind="loft", profiles=["edge@20,0,0", "edge@20,20,40"], start="tangent", end="tangent")
            assert out["start_angle_deg"] < 1 and out["end_angle_deg"] < 1
            area = next(b["area_mm2"] for b in (await c.call("list_bodies"))["surfaces"] if b["name"] == out["feature"])
            assert 40 * math.hypot(40, 20) + 10 < area < 40 * 60
            await outline(c, {"type": "circle", "center": [100, 0], "radius": 20})
            await c.call("surface", kind="extrude", depth=20)
            flat = await c.call("fill_surface", edges=["edge@120,20,0"])
            assert flat["patch"]["area_mm2"] == pytest.approx(400 * math.pi, rel=1e-4)
            await c.call("feature_action", action="delete", features=[flat["feature"]])
            dome = await c.call("fill_surface", edges=["edge@120,20,0"], continuity="tangent")
            assert dome["patch"]["edge_angle_deg"] < 1 and dome["patch"]["area_mm2"] > 1.5 * 400 * math.pi
            await c.call("fill_surface", edges=["edge@120,0,0"], continuity="tangent")
            box = await c.call("bounding_box")
            assert box["max"][1] > 45 and box["min"][1] < -25, box  # out of the tube at both ends, not back into it
            # four flat walls take no smooth patch; SolidWorks lays it flat, and that is told
            await outline(c, {"type": "rectangle", "center": [200, 0], "width": 40, "height": 30})
            await c.call("surface", kind="extrude", depth=20)
            assert "kink of 90.0" in await c.fails("fill_surface", edges=["edge@220,20,0", "edge@180,20,0", "edge@200,20,15", "edge@200,20,-15"], continuity="tangent")
        finally:
            await c.call("close_document")

    run(tmp_path, body)
