"""Assemblies, inspection and tolerance stacks against a real SolidWorks."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()


async def part(c: Session, name: str, entities: list[dict], depth: float, plane: str = "plane:Front", material: str | None = None) -> str:
    """A saved one-extrusion part; returns the name of its depth dimension."""
    await c.call("new_document", kind="part")
    await c.call("start_sketch", on=plane)
    await c.call("sketch", entities=entities)
    await c.call("finish_sketch")
    boss = (await c.call("extrude", depth=depth))["feature"]
    if material:
        await c.call("set_material", material=material)
    await c.call("save_document", path=name)
    await c.call("close_document")
    return f"D1@{boss}"


def circle(d: float, at: tuple = (0, 0)) -> dict:
    return {"type": "circle", "center": list(at), "diameter": d}


def rectangle(a: tuple, b: tuple) -> dict:
    return {"type": "rectangle", "corner1": list(a), "corner2": list(b)}


async def names(c: Session, *types: str) -> list[str]:
    """Features of these types (sketches, mates in error) in the tree."""
    return [f["name"] for f in (await c.call("list_features"))["features"] if f["type"] in types]


async def placed(c: Session, name: str) -> dict:
    """A component's row: SolidWorks lists them in no particular order."""
    return next(r for r in (await c.call("list_components"))["components"] if r["name"] == name)


def test_bill_and_clashes_of_a_nested_assembly(tmp_path: Path):
    """Each part once, each configuration on a line of its own with its own mass and number; clashes inside a sub-assembly."""

    async def body(c: Session):
        await part(c, "plate.sldprt", [rectangle((-30, -20), (30, 20))], 5, material="6061 Alloy")
        depth = await part(c, "pin.sldprt", [circle(10)], 10)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="plate.sldprt", fix=True)
            for name, length, at in (("-001", 10, [0, 0, -2]), ("-002", 50, [100, 0, 0])):
                await c.call("open_document", path="pin.sldprt")
                table = await c.call("configuration_table", rows=[{"config": name, "dimensions": {depth: length}, "properties": {"PartNo": f"PIN{name}"}}])
                assert next(r for r in table["configurations"] if r["config"] == name)[depth] == length
                await c.call("custom_properties", set={"Description": "Pin"})
                await c.call("configurations", action="activate", name=name)
                await c.call("save_document")
                await c.call("close_document")
                await c.call("insert_component", path="pin.sldprt", position=at)
            assert {r["name"]: r.get("configuration") for r in (await c.call("list_components"))["components"]} == {"plate-1": None, "pin-1": "-001", "pin-2": "-002"}
            kit = (await c.call("subassembly", action="form", components=["plate-1", "pin-1"], name="Kit"))["subassembly"]
            whole = (await c.call("mass_properties"))["mass_kg"] * 1000
            top = await c.call("bom")
            assert [(r["qty"], r["configuration"]) for r in top["lines"]] == [(1, "Default"), (1, "-002")]
            assert top["total_mass_g"] == pytest.approx(whole, abs=0.02) and "pin.sldprt" in top["warning"].lower()  # no material on the pin
            parts = await c.call("bom", top_level_only=False)
            assert [(r["file"].lower(), r["part_no"], r["description"]) for r in parts["lines"]] == [
                ("plate.sldprt", None, None), ("pin.sldprt", "PIN-002", "Pin"), ("pin.sldprt", "PIN-001", "Pin")]
            assert [r["unit_mass_g"] for r in parts["lines"]] == pytest.approx([60 * 40 * 5 * 2.7e-3, math.pi * 1.25, math.pi * 0.25], abs=0.01)
            assert parts["parts"] == 3 and parts["total_mass_g"] == pytest.approx(whole, abs=0.03)

            clash = await c.call("interference_check")
            assert clash["interferences"] == 1 and clash["items"][0]["volume_mm3"] == pytest.approx(math.pi * 25 * 5, abs=0.01)
            assert (await c.call("interference_check", treat_subassemblies_as_components=True))["interferences"] == 0
            (tmp_path / "kit.sldasm").write_bytes(b"somebody's work")
            assert "overwrite" in await c.fails("subassembly", action="save_out", name="Kit", path="kit.sldasm")
            assert (tmp_path / "kit.sldasm").read_bytes() == b"somebody's work" and kit in [r["name"] for r in (await c.call("list_components"))["components"]]
            await c.call("subassembly", action="save_out", name="Kit", path="kit.sldasm", overwrite=True)
            assert (tmp_path / "kit.sldasm").stat().st_size > 1000
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_mates_that_do_not_work_are_taken_out(tmp_path: Path):
    """An over-defining mate, a path that cannot be reached and a start outside the limits leave the assembly as it was."""

    async def body(c: Session):
        plate = [rectangle((0, 0), (60, 30)), circle(10, (15, 15))]
        await part(c, "base.sldprt", [*plate, circle(10, (45, 15))], 10)
        await part(c, "cover.sldprt", [*plate, circle(10, (46, 15))], 10)  # a hole 1 mm out of place
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="base.sldprt", fix=True)
            await c.call("insert_component", path="cover.sldprt", position=[3, 4, 30])

            async def state() -> tuple:
                cover = await placed(c, "cover-1")
                return cover["origin_mm"], cover["constrained"], await names(c, "ProfileFeature", "3DProfileFeature")

            assert (await state())[1] == "under"
            assert "outside the limits" in await c.fails("add_mate", type="limit_distance", refs=["face@cover-1/5,6,30", "face@base-1/2,2,10"], distance=0, minimum=5, maximum=20)
            gap = await c.call("add_mate", type="limit_distance", refs=["face@cover-1/5,6,30", "face@base-1/2,2,10"], minimum=5, maximum=20)
            assert (await state())[0][2] == pytest.approx(15, abs=0.001) and "warning" not in gap  # 5 mm above the base, not flush with it
            await c.call("add_mate", type="concentric", refs=["face@cover-1/23,19,20", "face@base-1/20,15,5"])
            await c.call("add_mate", type="parallel", refs=["face@cover-1/30,0,20", "face@base-1/30,0,5"])
            before = await state()
            assert before[0] == pytest.approx([0, 0, 15], abs=0.001)
            assert "taken out again" in await c.fails("add_mate", type="concentric", refs=["face@cover-1/51,15,20", "face@base-1/50,15,5"])
            assert await state() == before and (await c.call("list_features"))["rebuild_errors"] == 0
            await c.call("exploded_view", steps=[{"components": ["cover-1"], "direction": "z", "distance": 40}])  # shown elsewhere, held in the same place
            shown = await placed(c, "cover-1")
            assert shown["assembled_mm"] == before[0] and shown["origin_mm"][2] == pytest.approx(55, abs=0.001)
            assert "taken out again" in await c.fails("add_mate", type="concentric", refs=["face@cover-1/51,15,60", "face@base-1/50,15,5"])
            assert await placed(c, "cover-1") == shown
            await c.call("exploded_view", show=False)
            assert await state() == before and (await c.call("list_features"))["rebuild_errors"] == 0
            await c.call("start_sketch", on="plane:Front")  # two lines the cover cannot reach
            await c.call("sketch", entities=[{"type": "polyline", "points": [[0, 200], [50, 200], [80, 230]]}])
            track = (await c.call("finish_sketch"))["sketch"]
            before = await state()
            await c.fails("add_mate", type="path", refs=["vertex@cover-1/0,30,15", f"sketch:{track}"], path_orientation="fixed")
            assert await state() == before and (await c.call("list_features"))["rebuild_errors"] == 0

            # an assembly that is in error already says so, in the tree and on the next mate
            held = (await c.call("add_mate", type="distance", refs=["face@cover-1/5,6,15", "face@base-1/2,2,10"], distance=8))["mate"]
            await c.call("feature_action", features=[held], action="suppress")
            await c.call("add_mate", type="distance", refs=["face@cover-1/5,6,18", "face@base-1/2,2,10"], distance=12)
            await c.call("feature_action", features=[held], action="unsuppress")
            tree = await c.call("list_features")
            assert tree["rebuild_errors"] >= 1 and held in [f["name"] for f in tree["features"] if f.get("rebuild")]
            assert (await c.call("rebuild"))["ok"] is False
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_exploded_assembly_is_measured_as_assembled(tmp_path: Path):
    """A step that cannot be added takes those before it along; checks on an exploded assembly mean the assembled one."""

    async def body(c: Session):
        await part(c, "block.sldprt", [rectangle((0, 0), (20, 10))], 5)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="block.sldprt", fix=True)
            await c.call("insert_component", path="block.sldprt", position=[0, 0, 4])  # 1 mm into the first one
            assembled = await c.call("bounding_box")
            assert assembled["size"] == pytest.approx([20, 10, 9])
            up = {"components": ["comp:block-2"], "direction": "z", "distance": 40}
            assert "steps[1]" in await c.fails("exploded_view", steps=[up, {"components": ["block-1"], "direction": "up", "distance": 5}])
            assert "no exploded view" in await c.fails("exploded_view")
            ring = {"components": ["block-2", "block-2"], "radial": True, "distance": 5}  # one part has no ring to move out from
            assert "could not add the radial step" in await c.fails("exploded_view", steps=[ring])
            assert "no exploded view" in await c.fails("exploded_view")  # the one made for the step is gone with it
            out = await c.call("exploded_view", steps=[up])
            assert out["moved_mm"] == {"block-2": pytest.approx([0, 0, 40], abs=0.01)}
            row = await placed(c, "block-2")
            assert row["origin_mm"] == pytest.approx([0, 0, 44], abs=0.01) and row["assembled_mm"] == pytest.approx([0, 0, 4], abs=0.01)
            assert await c.call("bounding_box") == assembled
            assert (await c.call("interference_check"))["items"][0]["volume_mm3"] == pytest.approx(200, abs=0.01)
            assert "warning" in await c.call("measure", refs=["face@block-1/10,5,0", "face@block-2/10,5,49"])
            assert "exploded_view(show=False)" in await c.fails("motion_study", motors=[{"face": "face@block-2/10,5,49", "kind": "linear", "speed": 5}])
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_inspection_numbers(tmp_path: Path):
    """Exact boxes, clearances between holes, hidden bodies, the sign of the products of inertia, distances of faces."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Front")  # an L of two rectangles: its products of inertia are not zero
            await c.call("sketch", entities=[{"type": "polyline", "points": [[0, 0], [100, 0], [100, 20], [20, 20], [20, 60], [0, 60]], "closed": True}, circle(10, (30, 10)), circle(10, (80, 10))])
            await c.call("finish_sketch")
            await c.call("extrude", depth=10)
            holes = await c.call("measure", refs=["edge@35,10,10", "edge@85,10,10"])
            assert (holes["distance_mm"], holes["center_distance_mm"]) == pytest.approx((40, 50))
            mass = await c.call("mass_properties")
            x, y, _ = mass["center_of_mass_mm"]
            # Ixy = -sum(x*y*dm) of the two rectangles less the holes, about the centre of mass
            pieces = [(50, 10, 2000), (10, 40, 800), (30, 10, -25 * math.pi), (80, 10, -25 * math.pi)]
            rho = mass["mass_kg"] / sum(a for *_, a in pieces)
            assert mass["inertia_at_com_kg_mm2"]["Ixy"] == pytest.approx(-rho * sum((px - x) * (py - y) * a for px, py, a in pieces), rel=1e-3)
            assert mass["inertia_at_com_kg_mm2"]["Ixy"] > 0
            near = (await c.call("list_faces", near=[95, 5, 10], type="plane"))["faces"][0]
            assert near["distance_mm"] == 0 and near["normal"] == [0, 0, 1]
            assert [e["distance_mm"] for e in (await c.call("list_edges", near=[50, -3, 10], limit=1))["edges"]] == [3]

            await c.call("start_sketch", on="plane:Front")  # a separate body, a cylinder lying in no axis direction
            await c.call("sketch", entities=[{"type": "polyline", "points": [[200, 0], [230, 40], [222, 46], [192, 6]], "closed": True}, {"type": "centerline", "from": [200, 0], "to": [230, 40]}])
            await c.call("finish_sketch")
            await c.call("revolve", angle=360)
            box = await c.call("bounding_box")
            # a disc of radius 10 square to (0.6, 0.8, 0) reaches 10*0.8 in x, 10*0.6 in y and 10 in z from its centre
            assert box["max"] == pytest.approx([238, 60, 10], abs=0.001) and box["min"] == pytest.approx([0, -6, -10], abs=0.001)
            bodies = (await c.call("list_bodies"))["bodies"]
            assert len(bodies) == 2 and max(b["box_max"][0] for b in bodies) == pytest.approx(238, abs=0.001)
            disc = next(b for b in bodies if b["box_max"][0] > 200)
            alone = await c.call("mass_properties", bodies=[disc["name"]])
            assert alone["center_of_mass_mm"] == pytest.approx([215, 20, 0], abs=0.001) and alone["volume_mm3"] == pytest.approx(math.pi * 100 * 50, rel=1e-4)
            assert (await c.call("check_geometry"))["ok"] is True
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_changes_are_all_or_nothing(tmp_path: Path):
    """A refused dimension takes back the ones before it; unsuppress names what it leaves; a table keeps the active configuration."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[rectangle((0, 0), (40, 20))])
            await c.call("finish_sketch")
            boss = (await c.call("extrude", depth=10))["feature"]
            await c.call("start_sketch", on="face@20,10,10")
            await c.call("sketch", entities=[circle(8, (10, 10))])
            await c.call("finish_sketch")
            post = (await c.call("extrude", depth=6))["feature"]
            round_ = (await c.call("fillet", radius=1, edges=["edge@14,10,16"]))["feature"]

            async def depth() -> float:
                return next(d["value"] for d in (await c.call("dimensions", feature=boss))["dimensions"][boss] if d["name"].startswith(f"D1@{boss}"))

            assert "Nothing was changed" in await c.fails("set_dimensions", values={f"D1@{boss}": 12, "D9@Nowhere": 1})
            assert await depth() == 10
            await c.call("feature_action", features=[post], action="suppress")
            out = await c.call("feature_action", features=[post], action="unsuppress")
            assert out["still_suppressed"] == [round_]
            await c.call("feature_action", features=[round_], action="unsuppress")
            assert (await c.call("list_features"))["rebuild_errors"] == 0

            table = await c.call("configuration_table", columns=[f"D1@{post}"], rows=[{"config": "-001", "description": "Short", "dimensions": {f"D1@{boss}": 5}}])
            assert table["active"] == "Default" and await depth() == 10
            assert next(r for r in table["configurations"] if r["config"] == "-001") == {"config": "-001", f"D1@{post}": 6, f"D1@{boss}": 5}
            table = await c.call("configuration_table", rows=[{"config": "-001", "description": "Shorter", "dimensions": {f"D1@{boss}": 4}}])
            row = next(r for r in (await c.call("configurations"))["configurations"] if r["name"] == "-001")
            assert row["description"] == "Shorter"
            assert "no feature named 'Cut9'" in await c.fails("configuration_table", rows=[{"config": "-002"}, {"config": "-003", "suppress": ["Cut9"]}])
            assert sorted(r["name"] for r in (await c.call("configurations"))["configurations"]) == ["-001", "Default"]
            assert "Nothing was changed" in await c.fails("set_dimensions", values={f"D1@{post}": 7, f"D1@{boss}": -1e9})
            table = await c.call("configuration_table", columns=[f"D1@{post}", f"D1@{boss}"])  # back in every configuration
            assert {r["config"]: (r[f"D1@{post}"], r[f"D1@{boss}"]) for r in table["configurations"]} == {"Default": (6, 10), "-001": (6, 4)}
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_components_placed_and_mated_by_their_planes(tmp_path: Path):
    """Several instances of a configuration, turned; mates and distances by the planes, axes and origins inside the
    components; what list_mates says of them."""

    async def body(c: Session):
        await part(c, "base.sldprt", [rectangle((0, 0), (40, 20))], 10)
        depth = await part(c, "pin.sldprt", [circle(10)], 30)
        await c.call("open_document", path="pin.sldprt")
        await c.call("ref_axis", refs=["face@5,0,15"])
        await c.call("configuration_table", rows=[{"config": "-002", "dimensions": {depth: 50}}])
        await c.call("save_document")
        await c.call("close_document")
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="base.sldprt", fix=True)
            pins = await c.call("insert_component", path="pin.sldprt", positions=[[100, 0, 0], [130, 0, 0]], rotation=[90, 0, 0], configuration="-002")
            assert pins["components"] == ["pin-1", "pin-2"] and pins["configuration"] == "-002"
            row = await placed(c, "pin-1")
            assert (row["origin_mm"], row["rotation_deg"], row["configuration"]) == ([100, 0, 0], [90, 0, 0], "-002")
            box = await c.call("bounding_box")  # a pin along +Z, 50 long, points down after a quarter turn about X
            assert box["min"] == pytest.approx([0, -50, -5], abs=0.001) and box["max"] == pytest.approx([135, 20, 10], abs=0.001)
            assert "Default" in await c.fails("insert_component", path="pin.sldprt", configuration="-009")
            assert (await c.call("insert_component", path="pin.sldprt", position=[0, 0, 200]))["configuration"] == "Default"
            assert len((await c.call("list_components"))["components"]) == 4

            assert (await c.call("measure", refs=["plane:base-1/Right", "plane:pin-1/Right"]))["distance_mm"] == pytest.approx(100)
            assert (await c.call("measure", refs=["axis:pin-1/Axis1", "axis:pin-2/Axis1"]))["distance_mm"] == pytest.approx(30)
            assert (await c.call("measure", refs=["point:pin-3/Origin", "point:Origin"]))["distance_mm"] == pytest.approx(200)
            assert "It has Axis1" in await c.fails("measure", refs=["axis:pin-1/Axis9"])

            far = (await c.call("add_mate", type="distance", refs=["plane:base-1/Right", "plane:pin-1/Right"], distance=60))["mate"]
            low = (await c.call("add_mate", type="limit_distance", refs=["plane:base-1/Top", "plane:pin-2/Front"], minimum=5, maximum=20, distance=8))["mate"]
            top = (await c.call("add_mate", type="coincident", refs=["point:pin-3/Origin", "point:Origin"]))["mate"]
            assert (await placed(c, "pin-3"))["origin_mm"] == pytest.approx([0, 0, 0], abs=0.001)
            listed = await c.call("list_mates")
            rows = {r["name"]: r for r in listed["mates"]}
            assert listed["count"] == 3 and "in_error" not in listed and "pin-1" in listed["can_move"]
            assert sorted(rows[far]["components"]) == ["base-1", "pin-1"] and (rows[far]["value"], rows[far]["unit"]) == (60, "mm")
            assert {k: rows[low][k] for k in ("type", "minimum", "maximum", "value")} == {"type": "limit_distance", "minimum": 5, "maximum": 20, "value": 8}
            assert sorted(rows[top]["components"]) == ["assembly", "pin-3"] and rows[top]["entities"] == ["point", "point"]
            assert [r["name"] for r in (await c.call("list_mates", component="pin-2"))["mates"]] == [low]
            await c.call("set_dimensions", values={rows[far]["dimension"]: 70})
            assert abs((await placed(c, "pin-1"))["origin_mm"][0]) == pytest.approx(70, abs=0.001)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_components_changed_in_place(tmp_path: Path):
    """Move as far as the mates allow and bring partners along, turn, hide, fix, another configuration, another file."""

    async def body(c: Session):
        await part(c, "block.sldprt", [rectangle((0, 0), (40, 20))], 10)
        await c.call("open_document", path="block.sldprt")
        await c.call("save_document", path="blockb.sldprt")
        await c.call("close_document")
        depth = await part(c, "pin.sldprt", [circle(10)], 30)
        await c.call("open_document", path="pin.sldprt")
        await c.call("configuration_table", rows=[{"config": "-002", "dimensions": {depth: 50}}])
        await c.call("save_document")
        await c.call("close_document")
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="block.sldprt", fix=True)
            await c.call("insert_component", path="block.sldprt", position=[0, 0, 30])
            await c.call("insert_component", path="pin.sldprt", position=[100, 0, 0])
            gap = (await c.call("add_mate", type="distance", refs=["face@block-1/10,5,10", "face@block-2/10,5,30"], distance=20))["mate"]

            async def edit(*names: str, **what) -> dict:
                return await c.call("edit_component", components=list(names), **what)

            moved = await edit("block-2", action="move", offset=[5, 0, 0])
            assert moved["components"][0]["origin_mm"] == [5, 0, 30] and "also_moved" not in moved and moved["components"][0]["constrained"] == "under"
            assert gap in await c.fails("edit_component", components=["block-2"], action="move", offset=[0, 0, 7])
            assert (await placed(c, "block-2"))["origin_mm"] == [5, 0, 30]
            moved = await edit("block-1", action="move", position=[0, 0, -3])
            assert moved["also_moved"] == ["block-2"] and moved["components"][0]["fixed"] is True
            assert (await placed(c, "block-2"))["origin_mm"] == pytest.approx([5, 0, 27], abs=0.001)
            moved = await edit("block-1", "block-2", action="move", offset=[0, 0, 3])
            assert [r["origin_mm"][2] for r in moved["components"]] == pytest.approx([0, 30], abs=0.001)

            assert (await edit("pin-1", action="move", rotation=[0, 90, 0]))["components"][0]["rotation_deg"] == [0, 90, 0]
            assert (await edit("pin-1", action="configuration", configuration="-002"))["components"][0]["configuration"] == "-002"
            assert (await c.call("bounding_box"))["max"][0] == pytest.approx(150, abs=0.001)  # 50 long along X from x = 100
            assert "-002" in await c.fails("edit_component", components=["pin-1"], action="configuration", configuration="-009")
            assert (await edit("pin-1", action="hide"))["components"][0]["hidden"] is True
            assert "hidden" not in (await edit("pin-1", action="show"))["components"][0]
            assert (await edit("pin-1", action="fix"))["components"][0]["fixed"] is True
            assert "fixed" not in (await edit("pin-1", action="float"))["components"][0]

            swapped = await edit("block-2", action="replace", path="blockb.sldprt")
            name = swapped["components"][0]["name"]
            assert name.startswith("blockb-") and swapped["components"][0]["origin_mm"] == pytest.approx([5, 0, 30], abs=0.001) and "mate_errors" not in swapped
            broken = await edit(name, action="replace", path="pin.sldprt")
            assert list(broken["mate_errors"]) == [gap]
            listed = await c.call("list_mates")
            assert listed["in_error"] == 1 and "error" in listed["mates"][0]
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_clearances_and_masses_of_a_selection(tmp_path: Path):
    """Gaps between boxes and a pin, by themselves and in a sub-assembly; mass and inertia of a part of the assembly."""

    async def body(c: Session):
        await part(c, "block.sldprt", [rectangle((0, 0), (40, 20))], 10)
        await part(c, "pin.sldprt", [circle(10)], 30)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="block.sldprt", fix=True)
            await c.call("insert_component", path="block.sldprt", positions=[[43, 0, 0], [0, 20, 0]])  # 3 mm beside the first, and on it
            await c.call("insert_component", path="pin.sldprt", position=[100, 10, 0])
            assert set(await c.call("interference_check")) == {"interferences", "items"}
            near = await c.call("interference_check", minimum_clearance=5)
            assert near["interferences"] == 0 and near["clearance_ok"] is False and [sorted(t) for t in near["touching"]] == [["block-1", "block-3"]]
            assert sorted((*sorted(r["components"]), r["distance_mm"]) for r in near["clearances"]) == [("block-1", "block-2", 3), ("block-2", "block-3", 3)]
            for least, ok in ((12, True), (20, False)):
                tip = await c.call("interference_check", minimum_clearance=least, components=["block-2", "pin-1"])
                assert tip["clearance_ok"] is ok and tip["clearances"][0]["distance_mm"] == pytest.approx(12)
                assert [p[:2] for p in tip["clearances"][0]["nearest_points_mm"]] == [[83, 10], [95, 10]]

            mass = 0.03 * math.pi * 0.005**2 * 1000  # kg, no material: 1000 kg/m3
            pin = await c.call("mass_properties", components=["pin-1"], about=[100, 10, -15])
            assert pin["mass_kg"] == pytest.approx(mass, rel=1e-3) and pin["center_of_mass_mm"] == pytest.approx([100, 10, 15], abs=0.001)
            across = mass * (3 * 5**2 + 30**2) / 12
            assert pin["inertia_at_com_kg_mm2"]["Ixx"] == pytest.approx(across, abs=1e-4)
            assert pin["inertia_about_point_kg_mm2"]["Ixx"] == pytest.approx(across + mass * 30**2, abs=1e-3)
            assert pin["inertia_about_point_kg_mm2"]["Izz"] == pytest.approx(mass * 12.5, abs=1e-4)
            assert [abs(v) for v in pin["principal_axes"][0]] == pytest.approx([0, 0, 1], abs=1e-5)
            assert pin["radii_of_gyration_mm"][0] == pytest.approx(math.sqrt(12.5), abs=0.001)

            kit = (await c.call("subassembly", action="form", components=["block-3", "pin-1"], name="Kit"))["subassembly"]
            gap = (await c.call("interference_check", minimum_clearance=1, components=["block-2", kit]))["clearances"][0]
            assert gap["distance_mm"] == pytest.approx(3) and gap["ok"] is True and gap["between"][1].startswith(f"{kit}/block-")
            wide = await c.call("interference_check", minimum_clearance=60, components=[kit])  # its block lies on block-1, and its pin stands 55 mm from that
            assert [sorted(t) for t in wide["touching"]] == [sorted(["block-1", kit])] and wide["clearance_ok"] is False
            assert sorted((next(n for n in r["components"] if n != kit), r["distance_mm"]) for r in wide["clearances"]) == [("block-1", 55), ("block-2", 3)]
            shares = {r["component"]: r["mass_kg"] for r in (await c.call("mass_properties", by_component=True))["by_component"]}
            assert shares == {"block-1": 0.008, "block-2": 0.008, kit: pytest.approx(0.008 + mass, abs=1e-5)}
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_component_whose_file_is_gone(tmp_path: Path):
    """SolidWorks only shows it as suppressed: the list and the bill say that its file is missing. The same file under another name takes its
    place with its mates; another one, open or not, is inserted anew there, as SolidWorks would ask for the right file in a dialog."""

    async def body(c: Session):
        await part(c, "block.sldprt", [rectangle((0, 0), (40, 20))], 10)
        await part(c, "gone.sldprt", [circle(10)], 30)
        await c.call("new_document", kind="assembly")
        await c.call("insert_component", path="block.sldprt", fix=True)
        await c.call("insert_component", path="gone.sldprt", position=[80, 0, 0])
        await c.call("save_document", path="kit.sldasm")
        await c.call("close_document")
        (tmp_path / "gone.sldprt").unlink()
        await c.call("open_document", path="kit.sldasm")
        try:
            row = await placed(c, "gone-1")
            assert row["file_missing"] is True and "suppressed" not in row and "file_missing" not in await placed(c, "block-1")
            bill = await c.call("bom")
            assert bill["file_missing"] == ["gone-1"] and bill["parts"] == 1
            for tool, args in (("interference_check", {"minimum_clearance": 5}), ("mass_properties", {}), ("bounding_box", {})):
                out = await c.call(tool, **args)
                assert out["file_missing"] == ["gone-1"] and "gone-1 is missing" in out["warning"] and out.get("clearance_ok") in (None, False)
            assert "file is missing" in await c.fails("edit_component", components=["gone-1"], action="hide")
            there = await c.call("edit_component", components=["gone-1"], action="replace", path="block.sldprt")
            assert there["components"][0]["origin_mm"] == [80, 0, 0] and "suppressed" not in there["components"][0] and (await c.call("bom"))["parts"] == 2
            assert "inserted anew where gone-1 stood" in there["warning"] and "The mates" not in there["warning"] and len((await c.call("list_components"))["components"]) == 2
        finally:
            await c.call("close_document", save=False)
        await part(c, "other.sldprt", [circle(12)], 25)
        for new, stays in (("moved.sldprt", True), ("other.sldprt", False)):  # one that no document holds open
            await part(c, "lost.sldprt", [circle(10)], 30)
            await c.call("new_document", kind="assembly")
            await c.call("insert_component", path="block.sldprt", fix=True)
            await c.call("insert_component", path="lost.sldprt", position=[80, 20, 7], rotation=[0, 0, 30])
            await c.call("add_mate", type="distance", refs=["plane:lost-1/Front", "plane:block-1/Front"], distance=7)
            stood = (await placed(c, "lost-1"))["origin_mm"]
            assert [*stood[:2], abs(stood[2])] == [80, 20, 7], stood  # the mate has two sides
            await c.call("save_document", path=f"kit_{stays}.sldasm")
            await c.call("close_document")
            (tmp_path / "lost.sldprt").rename(tmp_path / ("moved.sldprt" if stays else "kept.sldprt"))
            await c.call("open_document", path=f"kit_{stays}.sldasm")
            try:
                there = await c.call("edit_component", components=["lost-1"], action="replace", path=new)
                row = there["components"][0]
                assert row["origin_mm"] == stood and row["rotation_deg"] == [0, 0, 30] and "suppressed" not in row and row["file"].lower().endswith(new), there
                mates = (await c.call("list_mates"))["mates"]
                assert (len(mates), "warning" in there) == ((1, False) if stays else (0, True)) and len((await c.call("list_components"))["components"]) == 2, (there, mates)
                if stays:
                    assert mates[0]["value"] == 7 and sorted(mates[0]["components"]) == ["block-1", row["name"]] and "error" not in mates[0], mates
                else:
                    assert "went with it (Distance1)" in there["warning"], there
                await c.call("save_document")
                await c.call("close_document")  # what is there now is there again
                await c.call("open_document", path=f"kit_{stays}.sldasm")
                assert "suppressed" not in await placed(c, row["name"]) and "file_missing" not in await placed(c, row["name"])
                if stays:  # one that is suppressed, with its file there, gets another file and stays suppressed until it is brought back
                    await c.call("feature_action", features=[row["name"]], action="suppress")
                    there = await c.call("edit_component", components=[row["name"]], action="replace", path="other.sldprt")
                    name = there["components"][0]["name"]
                    assert there["components"][0]["suppressed"] is True and "is suppressed as before" in there["warning"], there
                    await c.call("feature_action", features=[name], action="unsuppress")
                    now, mates = await placed(c, name), (await c.call("list_mates"))["mates"]
                    assert now["origin_mm"] == stood and now["file"].lower().endswith("other.sldprt") and "suppressed" not in now, now
                    assert [m["value"] for m in mates] == [7] and sorted(mates[0]["components"]) == ["block-1", name] and "error" not in mates[0], mates
            finally:
                await c.call("close_document", save=False)

    run(tmp_path, body)


def test_motion_study_counts_turns(tmp_path: Path):
    """A full turn is 360 deg, a partner geared up 4:1 makes 4; a study that fails is gone, and the next one works."""

    async def body(c: Session):
        await part(c, "shaft.sldprt", [circle(10)], 20)
        await part(c, "rotor.sldprt", [circle(40), circle(10)], 5)
        await c.call("new_document", kind="assembly")
        try:
            for i, x in ((1, 0), (2, 60)):
                await c.call("insert_component", path="shaft.sldprt", position=[x, 0, 0], fix=True)
                await c.call("insert_component", path="rotor.sldprt", position=[x, 0, 0])
                await c.call("add_mate", type="concentric", refs=[f"face@rotor-{i}/{x + 5},0,2.5", f"face@shaft-{i}/{x + 5},0,10"])
                await c.call("add_mate", type="coincident", refs=[f"face@rotor-{i}/{x + 15},0,0", f"face@shaft-{i}/{x},0,0"])
            await c.call("add_mate", type="gear", refs=["face@rotor-1/20,0,2.5", "face@rotor-2/80,0,2.5"], ratio=[40, 10])
            motor = {"face": "face@rotor-1/20,0,2.5", "rpm": 60}
            assert "outside the study" in await c.fails("motion_study", motors=[motor], times=[0.5, 2])
            # a flat face turns no rotary motor: found out only when the study exists
            await c.fails("motion_study", motors=[{"face": "edge@rotor-1/20,0,0", "kind": "linear", "speed": 5}, {"face": "plane:Front", "rpm": 5}])
            out = await c.call("motion_study", motors=[motor], duration=1.0, times=[0.7, 1.0])
            slow, fast = ([r["components"][n] for r in out["results"]] for n in ("rotor-1", "rotor-2"))
            assert [r["turned_deg"] for r in slow] == pytest.approx([252, 360], abs=0.1)
            assert [r["turned_deg"] for r in fast] == pytest.approx([1008, 1440], abs=0.4)
            assert slow[0]["axis"] == slow[1]["axis"] == [-a + 0.0 for a in fast[0]["axis"]] and abs(slow[0]["axis"][2]) == 1
            assert not {"warning", "turned_note", "motor_note"} & out.keys()
            assert out["study"].endswith("2")  # the failed one is gone
            back = await c.call("motion_study", motors=[{**motor, "rpm": -600}], duration=0.5)
            turned = back["results"][0]["components"]["rotor-1"]
            assert turned["turned_deg"] == pytest.approx(360, abs=2) and turned["axis"] == [-a + 0.0 for a in slow[0]["axis"]]
            assert "120 rpm" in back["motor_note"]
            await c.call("add_mate", type="lock", refs=["comp:rotor-1", "comp:shaft-1"])  # on the model, not on a study's tab
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_mates_take_alignment_and_place_in_the_slot(tmp_path: Path):
    """A hinge and a screw either way up; a pin at a quarter of a slot from one end or the other."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        await c.call("start_sketch", on="plane:Top")
        await c.call("sketch", entities=[rectangle((-40, -20), (40, 20)), {"type": "slot", "start": [-20, 0], "end": [20, 0], "width": 8}, circle(6, (30, 0))])
        await c.call("finish_sketch")
        await c.call("extrude", depth=5)
        await c.call("save_document", path="plate.sldprt")
        await c.call("close_document")
        await part(c, "pin.sldprt", [circle(8)], 20, plane="plane:Top")
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="plate.sldprt", fix=True)
            await c.call("insert_component", path="plate.sldprt", position=[0, 20, 0])
            await c.call("insert_component", path="pin.sldprt", position=[10, -5, 7])

            async def mated(name: str, **args) -> tuple[list[float], list[float]]:
                """Where a component goes with a mate, and how it is turned; the mate is taken out again and the component put back."""
                start = await placed(c, name)
                out = await c.call("add_mate", **args)
                assert "warning" not in out
                row = await placed(c, name)
                await c.call("feature_action", features=[out["mate"]], action="delete")
                await c.call("edit_component", components=[name], action="move", position=start["origin_mm"], rotation=start.get("rotation_deg", [0, 0, 0]))
                return row["origin_mm"], row.get("rotation_deg", [0, 0, 0])

            hinge = {"type": "hinge", "refs": ["face@plate-1/33,2.5,0", "face@plate-2/33,22.5,0"], "faces": ["face@plate-1/0,5,15", "face@plate-2/0,20,15"]}
            for alignment, upright in (("closest", True), ("anti_aligned", True), ("aligned", False)):  # the faces look at each other, or the same way
                _, turned = await mated("plate-2", alignment=alignment, **hinge)
                up = math.cos(math.radians(turned[0])) * math.cos(math.radians(turned[2]))
                assert up == pytest.approx(1 if upright else -1, abs=1e-6), (alignment, turned)
            slot = {"type": "slot", "refs": ["face@plate-1/24,2.5,0", "face@pin-1/14,5,7"]}
            ends = [(await mated("pin-1", slot_position="percent", percent=25, flip=flip, **slot))[0][0] for flip in (False, True)]
            assert sorted(ends) == pytest.approx([-10, 10], abs=0.001)
            assert "slot_position='distance' needs distance" in await c.fails("add_mate", slot_position="distance", **slot)
            assert (await c.call("list_mates"))["count"] == 0
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_limit_of_a_flap_in_a_sub_assembly(tmp_path: Path):
    """The limit ties a part inside the sub-assembly that the motor turns: 30 deg pass its stop at 10 deg, if that is the side it turns to."""

    async def body(c: Session):
        await part(c, "spar.sldprt", [rectangle((-40, -10), (8, 10)), circle(6)], 20)
        await part(c, "flap.sldprt", [rectangle((-8, -5), (60, 5)), circle(6)], 20)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="spar.sldprt", fix=True)
            await c.call("insert_component", path="flap.sldprt", position=[0, 0, 25])
            kit = (await c.call("subassembly", action="form", components=["flap-1"], name="Kit"))["subassembly"]
            flap = f"{kit}/flap-1"
            await c.call("add_mate", type="concentric", refs=["face@spar-1/3,0,10", f"face@{flap}/3,0,35"])
            await c.call("add_mate", type="coincident", refs=["face@spar-1/-20,0,20", f"face@{flap}/30,0,25"])
            await c.call("add_mate", type="limit_angle", refs=[f"face@{flap}/30,5,35", "face@spar-1/-20,10,10"], minimum=-10, maximum=40)
            motor = {"face": f"face@{flap}/3,0,35", "kind": "rotary", "rpm": 10}
            out = await c.call("motion_study", motors=[motor], duration=0.5)
            lim = out["limit_mates_off"][0]
            assert lim["components"] == [flap, "spar-1"] and max(map(abs, lim["turned_deg"])) == pytest.approx(30, abs=0.1) and [abs(v) for v in lim["axis"]] == [0, 0, 1]
            assert 1 / 6 < lim["possibly_exceeded_at_s"] <= 0.2 and "exceeded_at_s" not in lim and "motor_note" not in out
            assert out["results"][0]["components"][kit]["turned_deg"] == pytest.approx(30, abs=0.1)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_limit_angles_on_either_side_of_zero(tmp_path: Path):
    """SolidWorks makes no limit angle that starts below 0 deg and ignores the sign of its value: both are refused with what does it instead."""

    async def body(c: Session):
        await part(c, "post.sldprt", [circle(10)], 20)
        await part(c, "flap.sldprt", [rectangle((-8, -8), (60, 8)), circle(10)], 5)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="post.sldprt", fix=True)
            await c.call("insert_component", path="flap.sldprt")
            await c.call("add_mate", type="concentric", refs=["face@flap-1/5,0,2.5", "face@post-1/5,0,10"])
            await c.call("add_mate", type="coincident", refs=["plane:flap-1/Front", "plane:Front"])
            limit = {"type": "limit_angle", "refs": ["plane:flap-1/Top", "plane:Top"]}

            async def turned() -> float:
                return (await placed(c, "flap-1"))["rotation_deg"][2]

            for stands in (3, -3):  # an angle opens to the side where the part is, flipped to the other one
                for flip in (False, True):
                    await c.call("edit_component", components=["flap-1"], action="move", rotation=[0, 0, stands])
                    swing = (await c.call("add_mate", **limit, angle=5, minimum=0, maximum=40, flip=flip))["mate"]
                    side = await turned()
                    assert side == pytest.approx(math.copysign(5, -stands if flip else stands)), (stands, flip)
                    assert "-5 would put the parts where 5 puts them" in await c.fails("set_dimensions", values={f"D1@{swing}": -5}) and await turned() == side
                    await c.call("feature_action", features=[swing], action="delete")
            stands = await turned()
            assert "flip=true, angle=5, minimum=-40, maximum=10" in await c.fails("add_mate", **limit, angle=-5, minimum=-10, maximum=40)
            await c.call("add_mate", **limit, flip=True, angle=5, minimum=-40, maximum=10)
            assert await turned() == pytest.approx(-stands)
            reach = []
            for to in (60, -60):  # 5 deg are left to the one side and 45 to the other, whichever way the axis points
                out = await c.call("motion_range", drive={"component": "flap-1", "about": "face@post-1/5,0,10", "to": to, "steps": 6})
                reach.append(abs(out["blocked_at"][0]["value"]))
            assert sorted(reach) == pytest.approx([5, 45], abs=0.1), reach
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_stack_from_model_dimensions(tmp_path: Path):
    """An angle, a symmetric tolerance and an ISO fit of the model, each in its own unit; the worst case of a curved formula."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "polyline", "points": [[0, 0], [100, 0], [80, 45]], "closed": True}])
            made = await c.call("modify_sketch", operations=[{"op": "dimension", "items": ["seg@50,0"], "value": 100},
                                                             {"op": "dimension", "items": ["seg@50,0", "seg@40,22.5"], "value": 30}])
            sketch = (await c.call("finish_sketch"))["sketch"]
            depth = f"D1@{(await c.call('extrude', depth=10))['feature']}"
            base, angle = (f"{d}@{sketch}" for d in ("D1", "D2"))
            await c.call("save_document", path="wedge.sldprt")
            drawing = await c.call("create_drawing", sheet="A3", isometric=False)
            given = {base: {"type": "symmetric", "plus": 0.2}, angle: {"type": "symmetric", "plus": 0.5}, depth: {"type": "fit", "hole": "H7"}}
            for v in drawing["views"]:
                shown = {d["name"] for d in (await c.call("view_dimensions", view=v["name"]))["dimensions"]} & given.keys()
                if shown:
                    await c.call("view_dimensions", view=v["name"], tolerance={n: given.pop(n) for n in shown})
            assert not given, (given, made)
            out = await c.call("tolerance_stack", expression="base * sin(radians(angle)) + depth", contributors=[
                {"name": "base", "dimension": base}, {"name": "angle", "dimension": angle}, {"name": "depth", "dimension": depth}])
            assert [(r["nominal"], r["plus"], r["minus"], r.get("unit")) for r in out["contributors"]] == [
                (100, 0.2, 0.2, None), (30, 0.5, 0.5, "deg"), (10, 0.015, 0, None)]
            assert out["nominal"] == 60
            assert out["worst_case"] == pytest.approx([99.8 * math.sin(math.radians(29.5)) + 10, 100.2 * math.sin(math.radians(30.5)) + 10.015], abs=1e-3)
            assert "an angle, not a length" in await c.fails("tolerance_stack", contributors=[{"dimension": angle}])
        finally:
            await c.call("close_document")
            await c.call("close_document")

    run(tmp_path, body)
