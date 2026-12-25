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
