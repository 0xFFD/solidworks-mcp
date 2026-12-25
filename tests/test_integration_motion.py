"""Mechanisms led through their travel, motors, gravity, contact and springs, exploded views that turn, paths and stacks measured in the model, against a real SolidWorks."""

from __future__ import annotations

import math
import tempfile
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run
from test_integration_assembly import circle, names, part, placed, rectangle

pytestmark = pytest.mark.integration
needs_solidworks()


def slider(deg: float) -> float:
    """Where a slider stands that a rod of 60 mm ties to a crank of 20 mm."""
    t = math.radians(deg)
    return 20 * math.cos(t) + math.sqrt(3600 - (20 * math.sin(t)) ** 2)


async def places(c: Session) -> dict[str, tuple]:
    return {r["name"]: (r["origin_mm"], r.get("rotation_deg")) for r in (await c.call("list_components"))["components"]}


async def tree(c: Session) -> list[str]:
    out = await c.call("list_features")
    assert not out["rebuild_errors"], out
    return [f["name"] for f in out["features"]]


def same_places(a: dict, b: dict) -> bool:
    return a.keys() == b.keys() and all(math.dist(a[n][0], b[n][0]) < 1e-3 and a[n][1] == b[n][1] for n in a)


def test_motion_range_of_a_crank_slider(tmp_path: Path):
    """The slider in closed form at every angle, by the angle mate and by turning the crank; the end of the travel at a limit mate."""

    async def body(c: Session):
        await part(c, "pin.sldprt", [circle(10)], 40)
        await part(c, "crank.sldprt", [circle(60), circle(10), circle(8, (20, 0))], 5)
        await part(c, "rod.sldprt", [rectangle((-8, -8), (68, 8)), circle(8), circle(8, (60, 0))], 5)
        await part(c, "slider.sldprt", [rectangle((-12, -12), (12, 12)), circle(8)], 5)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="pin.sldprt", fix=True)
            for name, at in (("crank", [0, 0, 0]), ("rod", [20, 0, 5]), ("slider", [80, 0, 0])):
                await c.call("insert_component", path=f"{name}.sldprt", position=at)
            for kind, *refs in (("concentric", "face@crank-1/5,0,2.5", "face@pin-1/5,0,2.5"), ("coincident", "plane:crank-1/Front", "plane:Front"),
                                ("concentric", "face@rod-1/24,0,7.5", "face@crank-1/24,0,2.5"), ("coincident", "plane:rod-1/Front", "face@crank-1/0,20,5"),
                                ("coincident", "plane:slider-1/Front", "plane:Front"), ("coincident", "plane:slider-1/Top", "plane:Top"),
                                ("concentric", "face@slider-1/84,0,2.5", "face@rod-1/84,0,7.5")):
                await c.call("add_mate", type=kind, refs=refs)
            lead = (await c.call("add_mate", type="angle", refs=["plane:crank-1/Top", "plane:Top"], angle=10))["mate"]
            start, features = await places(c), await tree(c)
            out = await c.call("motion_range", drive={"mate": lead, "from": 0, "to": 180, "steps": 4}, report=["slider-1"], clearances=[["slider-1", "crank-1"]])
            row = [s["components"]["slider-1"] for s in out["steps"]]
            assert [r["origin_mm"][0] for r in row] == pytest.approx([slider(v) for v in (0, 45, 90, 135, 180)], abs=1e-3), out
            assert out["travel"]["slider-1"]["stroke_mm"] == pytest.approx([40, 0, 0], abs=1e-3) and out["travel"]["slider-1"]["turned_deg"] == [0, 0]
            assert out["steps"][0]["clearances_mm"][0] == pytest.approx(80 - 12 - 30, abs=1e-3) and out["minimum_clearance"][0]["minimum_mm"] == 0  # it runs over the disc
            assert not {"jumps", "blocked_at", "warning"} & out.keys() and out["returned_to_start"], out
            assert same_places(start, await places(c)) and await tree(c) == features
            # a full turn and more, past both dead centres; the ratio in the middle: -20 mm per radian
            turn = await c.call("motion_range", drive={"mate": lead, "values": [89, 90, 91, 181, 271, 361, 450]})
            assert turn["steps"][1]["components"]["slider-1"]["per_deg"]["mm"][0] == pytest.approx(-math.radians(20), abs=1e-4)
            assert [s["components"]["slider-1"]["origin_mm"][0] for s in turn["steps"][3:]] == pytest.approx([slider(v) for v in (181, 271, 361, 450)], abs=1e-3)
            assert sorted(map(abs, turn["travel"]["crank-1"]["turned_deg"])) == pytest.approx([79, 440], abs=0.01), turn["travel"]  # at 89 and at 450 deg, from 10
            # the slider stops at 50 mm: cos = (2500 + 400 - 3600) / 2000
            stop = (await c.call("add_mate", type="limit_distance", refs=["plane:slider-1/Right", "plane:Right"], minimum=50, maximum=100))["mate"]
            held = await c.call("motion_range", drive={"mate": lead, "from": 90, "to": 150, "steps": 2}, report=["slider-1"])
            assert held["blocked_at"][0]["value"] == pytest.approx(math.degrees(math.acos(-0.35)), abs=0.05) and held["positions_left_out"] == 2, held
            assert held["steps"][-1]["components"]["slider-1"]["origin_mm"][0] == pytest.approx(50, abs=0.02) and same_places(start, await places(c))
            await c.call("feature_action", features=[stop], action="delete")
            # without the mate that leads it: turned like with the mouse
            assert "is held in every direction" in await c.fails("motion_range", drive={"component": "crank-1", "about": "face@pin-1/5,0,30", "to": 90})
            assert "fixed" in await c.fails("motion_range", drive={"component": "pin-1", "along": "x", "to": 90})
            await c.call("feature_action", features=[lead], action="suppress")
            start = await places(c)
            free = await c.call("motion_range", drive={"component": "crank-1", "about": "face@pin-1/5,0,30", "to": 360, "steps": 8}, measure=[["face@slider-1/90,0,5", "plane:Right"]])
            at = [s["components"]["slider-1"]["origin_mm"][0] for s in free["steps"]]
            assert any(at == pytest.approx([slider(10 + s * 45 * k) for k in range(9)], abs=1e-3) for s in (1, -1)), free
            assert free["travel"]["crank-1"]["turned_deg"] == pytest.approx([0, 360], abs=0.01) and free["returned_to_start"] and same_places(start, await places(c))
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_motion_range_clearance_gears_and_a_push(tmp_path: Path):
    """The narrowest gap lies between two positions; a partner geared up 4:1; a block pushed along; all back at the start."""

    async def body(c: Session):
        await part(c, "arm.sldprt", [{"type": "slot", "start": [0, 0], "end": [30, 0], "width": 6}], 5)
        await part(c, "block.sldprt", [rectangle((0, 0), (5, 60))], 5)
        await part(c, "rotor.sldprt", [circle(40), circle(10)], 5)
        await part(c, "pin.sldprt", [circle(10)], 20)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="arm.sldprt")
            await c.call("insert_component", path="block.sldprt", position=[40, -30, 0], fix=True)
            await c.call("add_mate", type="coincident", refs=["point:arm-1/Origin", "point:Origin"])
            await c.call("add_mate", type="coincident", refs=["plane:arm-1/Front", "plane:Front"])
            lead = (await c.call("add_mate", type="angle", refs=["plane:arm-1/Top", "plane:Top"], angle=50))["mate"]
            # the round end of the arm (radius 3 on 30 mm) passes the wall at 40 mm when it points straight at it, at 0 deg: 40 - 30 - 3
            out = await c.call("motion_range", drive={"mate": lead, "from": 50, "to": -35, "steps": 5}, clearances=[["arm-1", "block-1"]], minimum_clearance=7.5)
            near = out["minimum_clearance"][0]
            assert near["minimum_mm"] == pytest.approx(7, abs=0.01) and near["at"] == pytest.approx(0, abs=1.5) and near["ok"] is out["clearance_ok"] is False, out
            assert out["steps"][0]["clearances_mm"][0] == pytest.approx(37 - 30 * math.cos(math.radians(50)), abs=1e-3)
            assert out["travel"]["arm-1"]["turned_deg"] == pytest.approx([0, 85], abs=0.01) or out["travel"]["arm-1"]["turned_deg"] == pytest.approx([-85, 0], abs=0.01)
            # a free block goes along x and nowhere else
            await c.call("insert_component", path="block.sldprt", position=[0, 100, 0])
            for plane in ("Front", "Right"):
                await c.call("add_mate", type="coincident", refs=[f"plane:block-2/{plane}", f"plane:{plane}"])
            start = await places(c)
            push = await c.call("motion_range", drive={"component": "block-2", "along": "y", "to": 40, "steps": 2})
            assert [s["components"]["block-2"]["origin_mm"] for s in push["steps"]] == [pytest.approx([0, y, 0], abs=1e-3) for y in (100, 120, 140)] and push["drive"]["unit"] == "mm"
            assert "arm-1" not in push["travel"] and same_places(start, await places(c))
            for i, x in ((1, 200), (2, 260)):
                await c.call("insert_component", path="pin.sldprt", position=[x, 0, 0], fix=True)
                await c.call("insert_component", path="rotor.sldprt", position=[x, 0, 0])
                await c.call("add_mate", type="concentric", refs=[f"face@rotor-{i}/{x + 5},0,2.5", f"face@pin-{i}/{x + 5},0,10"])
                await c.call("add_mate", type="coincident", refs=[f"plane:rotor-{i}/Front", "plane:Front"])
            await c.call("add_mate", type="gear", refs=["face@rotor-1/220,0,2.5", "face@rotor-2/280,0,2.5"], ratio=[40, 10])
            start = await places(c)
            geared = await c.call("motion_range", drive={"component": "rotor-1", "about": "face@pin-1/205,0,15", "to": 90, "steps": 9}, report=["rotor-1", "rotor-2"])
            turns = [geared["travel"][n]["turned_deg"] for n in ("rotor-1", "rotor-2")]
            assert [max(map(abs, t)) for t in turns] == pytest.approx([90, 360], abs=0.1) and same_places(start, await places(c)), geared
            assert abs(geared["steps"][4]["components"]["rotor-2"]["per_deg"]["deg"]) == pytest.approx(4, abs=1e-2) and "warning" not in geared, geared
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_motion_range_counts_whole_turns(tmp_path: Path):
    """A partner geared 1:12 makes a whole turn in each of the twelve default steps, as does nearly a screw with a lead of 4 mm whose
    nut goes 40 mm. A study counts the turns of a partner geared 1:16, and says of one geared 1:60 that it cannot tell."""

    async def body(c: Session):
        await part(c, "shaft.sldprt", [circle(10)], 20)
        await part(c, "rotor.sldprt", [circle(40), circle(10)], 5)
        await part(c, "nut.sldprt", [rectangle((-15, -15), (15, 15)), circle(8)], 10, "plane:Top")
        await part(c, "jackscrew.sldprt", [circle(8)], 60, "plane:Top")
        await c.call("new_document", kind="assembly")
        try:
            for i, x in ((1, 100), (2, 160)):
                await c.call("insert_component", path="shaft.sldprt", position=[x, 0, 0], fix=True)
                await c.call("insert_component", path="rotor.sldprt", position=[x, 0, 0])
                await c.call("add_mate", type="concentric", refs=[f"face@rotor-{i}/{x + 5},0,2.5", f"face@shaft-{i}/{x + 5},0,10"])
                await c.call("add_mate", type="coincident", refs=[f"plane:rotor-{i}/Front", "plane:Front"])
            wheels = ["face@rotor-1/120,0,2.5", "face@rotor-2/180,0,2.5"]
            gear = (await c.call("add_mate", type="gear", refs=wheels, ratio=[48, 4]))["mate"]
            await c.call("insert_component", path="nut.sldprt", position=[0, 0, 0])
            await c.call("insert_component", path="jackscrew.sldprt", position=[0, 0, 0])
            for plane in ("Front", "Right"):
                await c.call("add_mate", type="coincident", refs=[f"plane:nut-1/{plane}", f"plane:{plane}"])
            thread = ["face@nut-1/0,5,4", "face@jackscrew-1/0,30,-4"]
            await c.call("add_mate", type="concentric", refs=thread)
            await c.call("add_mate", type="coincident", refs=["plane:jackscrew-1/Top", "plane:Top"])
            await c.call("add_mate", type="screw", refs=thread, distance=4)
            start = await places(c)
            geared = await c.call("motion_range", drive={"component": "rotor-1", "about": "face@shaft-1/105,0,15", "to": 360})
            assert max(map(abs, geared["travel"]["rotor-2"]["turned_deg"])) == pytest.approx(4320, abs=0.5), geared
            assert [abs(s["components"]["rotor-2"]["per_deg"]["deg"]) for s in geared["steps"]] == pytest.approx([12] * 13, abs=0.01) and not {"warning", "jumps", "blocked_at"} & geared.keys(), geared
            lifted = await c.call("motion_range", drive={"component": "nut-1", "along": "y", "to": 40})
            assert max(map(abs, lifted["travel"]["jackscrew-1"]["turned_deg"])) == pytest.approx(3600, abs=0.5), lifted
            assert [abs(s["components"]["jackscrew-1"]["per_mm"]["deg"]) for s in lifted["steps"]] == pytest.approx([90] * 13, abs=0.05) and not {"warning", "jumps", "blocked_at"} & lifted.keys(), lifted
            assert same_places(start, await places(c))
            await c.call("feature_action", features=[gear], action="delete")
            gear = (await c.call("add_mate", type="gear", refs=wheels, ratio=[64, 4]))["mate"]
            study = await c.call("motion_study", motors=[{"face": wheels[0], "rpm": 60}])
            assert study["results"][0]["components"]["rotor-2"]["turned_deg"] == pytest.approx(5760, abs=1) and not {"turned_note", "motor_note"} & study.keys(), study
            await c.call("feature_action", features=[gear], action="delete")
            await c.call("add_mate", type="gear", refs=wheels, ratio=[240, 4])
            study = await c.call("motion_study", motors=[{"face": wheels[0], "rpm": 60}])  # 60 * 360 deg in 160 frames
            assert study["turned_note"].startswith("rotor-2 (about 135 deg from one to the next) turns too fast to count") and "motor_note" not in study, study
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_motion_range_past_a_dead_centre_in_small_steps(tmp_path: Path):
    """From exactly 180 or 0 deg an angle mate opens either way: the arm goes on, however short the steps are, or it is said that it does not."""

    async def body(c: Session):
        await part(c, "arm.sldprt", [{"type": "slot", "start": [0, 0], "end": [30, 0], "width": 6}], 5)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="arm.sldprt")
            await c.call("add_mate", type="coincident", refs=["point:arm-1/Origin", "point:Origin"])
            await c.call("add_mate", type="coincident", refs=["plane:arm-1/Front", "plane:Front"])
            lead = (await c.call("add_mate", type="angle", refs=["plane:arm-1/Top", "plane:Top"], angle=175))["mate"]
            start = await places(c)
            for values in ([175, 178, 179.9, 179.95, 180, 180.05, 180.1, 180.2, 182, 185], [5, 2, 0.05, 0, -0.05, -0.1, -0.2, -2, -5]):
                out = await c.call("motion_range", drive={"mate": lead, "values": values})
                turned = [s["components"]["arm-1"]["turned_deg"] for s in out["steps"]]
                assert [abs(t) for t in turned] == pytest.approx([abs(v - 175) for v in values], abs=0.01), out
                assert not {"blocked_at", "jumps", "warning"} & out.keys() and same_places(start, await places(c)), out
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_motion_range_adds_up_the_overlaps_of_a_pair(tmp_path: Path):
    """A bar 2 mm deep in both lugs of a bracket, 10 x 10 mm each: 400 mm3 for the pair, in one item of SolidWorks or in two."""

    async def body(c: Session):
        await part(c, "bracket.sldprt", [{"type": "polyline", "closed": True, "points": [[0, 0], [60, 0], [60, 20], [50, 20], [50, 10], [10, 10], [10, 20], [0, 20]]}], 10)
        await part(c, "bar.sldprt", [rectangle((0, 0), (60, 5))], 10)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="bracket.sldprt", fix=True)
            await c.call("insert_component", path="bar.sldprt", position=[0, 18, 0])
            for plane in ("Front", "Right"):
                await c.call("add_mate", type="coincident", refs=[f"plane:bar-1/{plane}", f"plane:{plane}"])
            items = (await c.call("interference_check"))["items"]
            assert sum(i["volume_mm3"] for i in items) == pytest.approx(400, abs=0.1) and len(items) in (1, 2), items
            out = await c.call("motion_range", drive={"component": "bar-1", "along": "y", "to": 12, "steps": 3}, interference=True)
            assert [(r["components"], r["at"], r["from"], r["also_at_the_start"]) for r in out["interferences"]] == [(["bar-1", "bracket-1"], 0, 0, True)], (items, out)
            assert out["interferences"][0]["volume_mm3"] == pytest.approx(400, abs=0.1) and ["interferences" in s for s in out["steps"]] == [True, False, False, False], (items, out)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


async def on_origin(c: Session) -> None:
    """Tie what the open sketch has at 0,0 to the origin, a point at a time: indices change with every edit."""
    here = lambda points: [p["i"] for p in points if math.hypot(*p["at"][:2]) < 1e-6]
    for k in range(len(here((await c.call("list_sketch"))["points"]))):
        await c.call("modify_sketch", operations=[{"op": "relation", "type": "coincident", "items": [f"pt:{here((await c.call('list_sketch'))['points'])[k]}", "origin"]}])


def test_stack_measured_on_a_part(tmp_path: Path):
    """The wall between a hole and the edge of a plate, H - L sin t - D / 2: each sensitivity by hand, both worst corners, and
    every dimension back at its value, also after a refusal."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[rectangle((0, 0), (120, 80))])
            await on_origin(c)
            await c.call("modify_sketch", operations=[{"op": "dimension", "items": ["seg@60,0"], "value": 120, "at": [60, -15]},
                                                      {"op": "dimension", "items": ["seg@120,40"], "value": 80, "at": [135, 40]}])
            await c.call("finish_sketch")
            await c.call("extrude", depth=12)
            await c.call("start_sketch", on="face@60,40,12")
            x, y = 100 * math.cos(math.radians(30)), 50
            await c.call("sketch", entities=[circle(10, (x, y)), {"type": "centerline", "from": [0, 0], "to": [x, y]}, {"type": "centerline", "from": [0, 0], "to": [40, 0]}])
            await on_origin(c)
            made = await c.call("modify_sketch", operations=[
                {"op": "relation", "type": "horizontal", "items": ["seg@30,0"]}, {"op": "dimension", "items": [f"seg@{x / 2},{y / 2}"], "value": 100, "at": [30, 40]},
                {"op": "dimension", "items": [f"seg@{x / 2},{y / 2}", "seg@30,0"], "value": 30, "at": [30, 8]}, {"op": "dimension", "items": [f"seg@{x + 5},{y}"], "value": 10, "at": [x + 15, y + 15]}])
            await c.call("finish_sketch")
            await c.call("extrude", cut=True, end="through_all", depth=10)
            sizes = {round(d["value"], 3): "@".join(d["name"].split("@")[:2]) for f in (await c.call("dimensions"))["dimensions"].values() for d in f}
            h, long, t, d = (sizes[v] for v in (80, 100, 30, 10))
            before = await c.call("dimensions")
            chain, wall = [{"dimension": n} for n in (h, long, t, d)], {"between": [f"face@{x},{y + 5},5", "face@10,80,5"]}
            assert "No tolerance on" in await c.fails("tolerance_stack", contributors=chain, result=wall)
            await c.call("set_dimensions", tolerances={h: {"plus": 0.2}, long: {"plus": 0.3}, t: {"plus": 0.5}, d: {"type": "bilateral", "plus": 0.1, "minus": 0.1}})
            out = await c.call("tolerance_stack", contributors=chain, result=wall, requirement={"min": 23.8})
            assert out["nominal"] == 25 and [r["sensitivity"] for r in out["contributors"]] == pytest.approx([1, -0.5, -1.51148, -0.5], abs=1e-3), (out, made)
            assert [(r["plus"], r["minus"], r["source"]) for r in out["contributors"]] == [(v, v, "model") for v in (0.2, 0.3, 0.5, 0.1)]
            assert out["worst_case_measured"] == pytest.approx([23.8439, 26.1554], abs=2e-4) and out["worst_case"] == pytest.approx([23.8462, 26.1576], abs=2e-4), out
            assert out["restored"] and out["rebuilds"] == 12 and out["worst_case_ok"] and "warning" not in out
            assert await c.call("dimensions") == before and (await c.call("measure", refs=wall["between"]))["distance_mm"] == 25
            angle = await c.call("tolerance_stack", contributors=[{"dimension": long}, {"dimension": t}], result={"between": ["point:Origin", wall["between"][0]], "value": "dy"})
            assert angle["nominal"] == 50 and [r["sensitivity"] for r in angle["contributors"]] == pytest.approx([0.5, 1.51148], abs=1e-3)
            # an equation holds the diameter, and a hole past the edge breaks nothing but the gap: below zero
            await c.call("equations", set={d: f'"{h}" / 8'})
            assert "an equation" in await c.fails("tolerance_stack", contributors=chain, result=wall)
            held = await c.call("tolerance_stack", contributors=[{"dimension": h}], result=wall)
            values = lambda out: {row["name"]: row["value"] for rows in out["dimensions"].values() for row in rows}  # noqa: E731
            assert held["contributors"][0]["sensitivity"] == pytest.approx(1 - 1 / 16, abs=1e-4) and values(await c.call("dimensions")) == values(before)
            await c.call("equations", set={d: ""})
            assert await c.call("dimensions") == before  # SolidWorks calls a dimension with an equation driven
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_stack_measured_in_an_assembly(tmp_path: Path):
    """Two plates of 12 and 8 mm in an opening of 20.5: a dimension of the assembly and two of its parts. The worst case is an overlap."""

    async def body(c: Session):
        square = [rectangle((0, 0), (40, 40))]
        await part(c, "floor.sldprt", square, 5)
        thick, thin = await part(c, "a.sldprt", square, 12), await part(c, "b.sldprt", square, 8)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="floor.sldprt", fix=True)
            await c.call("insert_component", path="floor.sldprt", position=[0, 0, 25.5])
            await c.call("insert_component", path="a.sldprt", position=[0, 0, 5])
            await c.call("insert_component", path="b.sldprt", position=[0, 0, 17])
            for name in ("floor-2", "a-1", "b-1"):
                for plane in ("Top", "Right"):
                    await c.call("add_mate", type="coincident", refs=[f"plane:{name}/{plane}", f"plane:{plane}"])
            await c.call("add_mate", type="coincident", refs=["face@a-1/20,20,5", "face@floor-1/20,20,5"])
            await c.call("add_mate", type="coincident", refs=["face@b-1/20,20,17", "face@a-1/20,20,17"])
            opening = f"D1@{(await c.call('add_mate', type='distance', refs=['face@floor-2/20,20,25.5', 'face@floor-1/20,20,5'], distance=20.5))['mate']}"
            start = await places(c)
            limits = [{"dimension": opening, "plus": 0.1, "minus": 0.1}, {"dimension": f"{thick}@a-1", "plus": 0.2, "minus": 0.2}, {"dimension": f"{thin}@b-1", "plus": 0.3, "minus": 0.3}]
            gap = {"between": ["face@b-1/20,20,25", "face@floor-2/20,20,25.5"]}
            out = await c.call("tolerance_stack", contributors=limits, result=gap, requirement={"min": 0})
            assert out["nominal"] == 0.5 and [r["sensitivity"] for r in out["contributors"]] == pytest.approx([1, -1, -1], abs=1e-5), out
            assert out["worst_case"] == out["worst_case_measured"] == [-0.1, 1.1] and out["worst_case_ok"] is False and out["rss_ok"] is True  # 0.5 -+ sqrt(0.01 + 0.04 + 0.09)
            assert out["rss"] == pytest.approx([0.1258, 0.8742], abs=1e-3) and same_places(start, await places(c))
            assert "a-1 has no dimension" in await c.fails("tolerance_stack", contributors=[{"dimension": f"D9@{thick.split('@')[1]}@a-1", "plus": 1}], result=gap)
        finally:
            await c.call("close_document")
        for name, depth, size in (("a.sldprt", thick, 12), ("b.sldprt", thin, 8)):
            await c.call("open_document", path=name)
            assert size in [d["value"] for f in (await c.call("dimensions"))["dimensions"].values() for d in f if d["name"].startswith(depth)]
            await c.call("close_document")

    run(tmp_path, body)


def test_stack_beside_the_stop_of_a_part_that_is_held(tmp_path: Path):
    """A plate held at 10 mm by one mate, with a limit mate that says how far it may go: SolidWorks gives the limit mate the
    distance there is at every rebuild, so it has no play to tell of."""

    async def body(c: Session):
        await part(c, "floor.sldprt", [rectangle((0, 0), (40, 40))], 5)
        await c.call("new_document", kind="assembly")
        try:
            for i, z in ((1, 0), (2, 15)):
                await c.call("insert_component", path="floor.sldprt", position=[0, 0, z], fix=i == 1)
                for plane in ("Top", "Right") if i > 1 else ():
                    await c.call("add_mate", type="coincident", refs=[f"plane:floor-{i}/{plane}", f"plane:{plane}"])
            faces = ["face@floor-2/20,20,15", "face@floor-1/20,20,5"]
            height = (await c.call("add_mate", type="distance", refs=faces, distance=10))["mate"]
            stop = (await c.call("add_mate", type="limit_distance", refs=faces, distance=10, minimum=5, maximum=15))["mate"]
            start = await places(c)
            out = await c.call("tolerance_stack", contributors=[{"dimension": f"D1@{height}", "plus": 0.2, "minus": 0.1}], result={"between": faces[::-1]})
            assert out["nominal"] == 10 and out["worst_case_measured"] == pytest.approx([9.9, 10.2], abs=1e-5) and out["restored"] is True and "warning" not in out, out
            assert same_places(start, await places(c))
            values = {m["name"]: m.get("value") for m in (await c.call("list_mates"))["mates"]}
            assert values[height] == values[stop] == 10, values
            # led by the stop the plate does not move, and that is said
            why = await c.fails("motion_range", drive={"mate": stop, "to": 15, "steps": 5})
            assert f"went back to 10 mm by itself: other mates hold its parts (Coincident1, Coincident2, {height})" in why and same_places(start, await places(c)), why
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_stack_with_a_limit_mate(tmp_path: Path):
    """A slide kept 1 to 5 mm above a plate that moves by 0.2 mm: it stays 1 mm above it, and the stack says that this is a choice.
    The range counts as a contributor."""

    async def body(c: Session):
        await part(c, "floor.sldprt", [rectangle((0, 0), (40, 40))], 5)
        await c.call("new_document", kind="assembly")
        try:
            for i, z in ((1, 0), (2, 15), (3, 21)):
                await c.call("insert_component", path="floor.sldprt", position=[0, 0, z], fix=i == 1)
                for plane in ("Top", "Right") if i > 1 else ():
                    await c.call("add_mate", type="coincident", refs=[f"plane:floor-{i}/{plane}", f"plane:{plane}"])
            height = f"D1@{(await c.call('add_mate', type='distance', refs=['face@floor-2/20,20,15', 'face@floor-1/20,20,5'], distance=10))['mate']}"
            stop = (await c.call("add_mate", type="limit_distance", refs=["face@floor-3/20,20,21", "face@floor-2/20,20,20"], distance=1, minimum=1, maximum=5))["mate"]
            start = await places(c)
            assert start["floor-3"][0][2] == pytest.approx(21, abs=1e-6), start
            moved = [{"dimension": height, "plus": 0.2, "minus": 0.2}]
            out = await c.call("tolerance_stack", contributors=moved, result={"between": ["face@floor-1/20,20,5", "face@floor-2/20,20,15"]})
            assert out["nominal"] == 10 and out["worst_case_measured"] == pytest.approx([9.8, 10.2], abs=1e-5) and out["restored"] is True and "warning" not in out, out
            assert same_places(start, await places(c)), (start, await places(c))
            slide = {"between": ["face@floor-1/20,20,5", "face@floor-3/20,20,21"]}
            out = await c.call("tolerance_stack", contributors=moved, result=slide)
            assert out["nominal"] == 16 and out["worst_case_measured"] == pytest.approx([15.8, 16.2], abs=1e-5) and out["restored"] is True, out
            assert f"within the limit mate {stop} (1 to 5 mm)" in out["warning"] and f"{{dimension: 'D1@{stop}', lower: 0, upper: 4}}" in out["warning"], out
            assert same_places(start, await places(c)), (start, await places(c))
            out = await c.call("tolerance_stack", contributors=[*moved, {"dimension": f"D1@{stop}", "lower": 0, "upper": 4}], result=slide)
            assert out["worst_case"] == pytest.approx([15.8, 20.2], abs=1e-5) == out["worst_case_measured"] and out["restored"] is True and "warning" not in out, out
            assert same_places(start, await places(c)), (start, await places(c))
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_stack_of_an_angle_past_zero(tmp_path: Path):
    """A flap that lies level at 0 deg, with a hole 50 mm out and 30 mm above the floor: 5 deg to either side take the hole down and up by
    50 sin 5. SolidWorks takes 355 for -5; the value of a limit angle opens to the same side on both sides of 0, so it has to stay on one."""

    async def body(c: Session):
        await part(c, "post.sldprt", [circle(10)], 20)
        await part(c, "floor.sldprt", [rectangle((0, 0), (80, 10))], 20)
        await part(c, "flap.sldprt", [rectangle((-8, -8), (60, 8)), circle(10), circle(6, (50, 0))], 5)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="post.sldprt", fix=True)
            await c.call("insert_component", path="floor.sldprt", position=[0, -40, 0], fix=True)
            await c.call("insert_component", path="flap.sldprt")
            await c.call("add_mate", type="concentric", refs=["face@flap-1/5,0,2.5", "face@post-1/5,0,10"])
            await c.call("add_mate", type="coincident", refs=["plane:flap-1/Front", "plane:Front"])
            result = {"between": ["face@floor-1/40,-30,10", "face@flap-1/53,0,2.5"], "value": "center_distance"}
            sides, reach = ["plane:flap-1/Top", "plane:Top"], 50 * math.sin(math.radians(5))
            held = (await c.call("add_mate", type="angle", refs=sides, angle=0))["mate"]
            start = await places(c)
            out = await c.call("tolerance_stack", contributors=[{"dimension": f"D1@{held}", "plus": 5, "minus": 5}], result=result)
            assert out["nominal"] == pytest.approx(30, abs=1e-6) and out["worst_case_measured"] == pytest.approx([30 - reach, 30 + reach], abs=1e-3) and out["restored"] is True, out
            assert same_places(start, await places(c)), (start, await places(c))
            await c.call("feature_action", features=[held], action="delete")
            stop = (await c.call("add_mate", type="limit_angle", refs=sides, angle=0, minimum=-10, maximum=40))["mate"]
            why = await c.fails("tolerance_stack", contributors=[{"dimension": f"D1@{stop}", "lower": -5, "upper": 5}], result=result)
            assert "passes 0 deg" in why and "Put an angle mate in its place" in why, why
            out = await c.call("tolerance_stack", contributors=[{"dimension": f"D1@{stop}", "lower": 0, "upper": 5}], result=result)
            low, high = out["worst_case_measured"]
            assert high - low == pytest.approx(reach, abs=1e-3) and 30 == pytest.approx(low if high > 31 else high, abs=1e-3) and out["restored"] is True, out
            assert same_places(start, await places(c)), (start, await places(c))
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_motion_range_to_the_ends_of_a_limit_mate(tmp_path: Path):
    """A slide 1 to 5 mm above a plate and a flap that turns from -10 to 40 deg, pushed and turned by themselves: SolidWorks takes a
    dragged component back to the value of its limit mate, so a mate leads them for the time."""

    async def body(c: Session):
        await part(c, "plate.sldprt", [rectangle((0, 0), (40, 40))], 5)
        await part(c, "shaft.sldprt", [circle(10)], 20)
        await part(c, "flap.sldprt", [rectangle((-8, -8), (60, 8)), circle(10)], 5)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="plate.sldprt", fix=True)
            await c.call("insert_component", path="plate.sldprt", position=[0, 0, 6])
            for plane in ("Top", "Right"):
                await c.call("add_mate", type="coincident", refs=[f"plane:plate-2/{plane}", f"plane:{plane}"])
            slide = (await c.call("add_mate", type="limit_distance", refs=["face@plate-2/20,20,6", "face@plate-1/20,20,5"], distance=1, minimum=1, maximum=5))["mate"]
            await c.call("insert_component", path="shaft.sldprt", position=[200, 0, 0], fix=True)
            await c.call("insert_component", path="flap.sldprt", position=[200, 0, 0])
            await c.call("add_mate", type="concentric", refs=["face@flap-1/205,0,2.5", "face@shaft-1/205,0,10"])
            await c.call("add_mate", type="coincident", refs=["plane:flap-1/Front", "plane:Front"])
            swing = (await c.call("add_mate", type="limit_angle", refs=["plane:flap-1/Top", "plane:Top"], angle=0, minimum=-10, maximum=40))["mate"]
            start, before, listed = await places(c), await tree(c), await c.call("list_mates")
            mates = listed["mates"]
            assert listed["can_move"] == [] and listed["within_limits"] == {"plate-2": [slide], "flap-1": [swing]}, listed
            assert (await placed(c, "flap-1"))["limit_mates"] == [swing] and (await placed(c, "flap-1"))["constrained"] == "fully"
            why = await c.fails("motion_range", drive={"mate": swing, "from": -10, "to": 40, "steps": 10})  # its value puts the flap on the same side as 10
            assert "cannot lead below 0 deg" in why and "component: 'flap-1'" in why and same_places(start, await places(c)), why

            async def led(ends: list[float], **drive) -> dict:
                out = await c.call("motion_range", drive=drive)
                assert [b["value"] for b in out.get("blocked_at", [])] == pytest.approx(ends, abs=0.03) and out["returned_to_start"] and "warning" not in out, out
                assert same_places(start, await places(c)) and await tree(c) == before and (await c.call("list_mates"))["mates"] == mates
                return out

            push = {"component": "plate-2", "along": "z"}
            free = await led([], **push, to=3, steps=3)
            assert [s["components"]["plate-2"]["origin_mm"][2] for s in free["steps"]] == pytest.approx([6, 7, 8, 9], abs=1e-3), free
            await led([4], **push, to=6, steps=3)
            await led([0], **{**push, "from": 3}, to=-2, steps=5)
            turn = {"component": "flap-1", "about": "face@shaft-1/205,0,10", "steps": 4}
            one = (await c.call("motion_range", drive={**turn, "to": 60}))["blocked_at"][0]["value"]
            assert one == pytest.approx(40, abs=0.03) or one == pytest.approx(10, abs=0.03), one  # which way is up to the axis
            await led([one], **turn, to=60)
            await led([one - 50], **turn, to=-60)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_followers_of_a_path(tmp_path: Path):
    """A block that turns with a path of a line and a bend of R 100: along the tangent, and as a chord of two corners on it. The same
    on the Top plane; a path with a corner leaves nothing behind."""

    async def body(c: Session):
        await part(c, "car.sldprt", [rectangle((0, 0), (40, 20))], 16)
        await c.call("new_document", kind="assembly")

        async def draw(plane: str, *entities: dict) -> str:
            await c.call("start_sketch", on=f"plane:{plane}")
            await c.call("sketch", entities=list(entities))
            return (await c.call("finish_sketch"))["sketch"]

        try:
            bend = {"type": "arc", "center": [100, 100], "start": [100, 0], "end": [200, 100]}
            way = await draw("Front", {"type": "line", "from": [0, 0], "to": [100, 0]}, bend)
            await c.call("insert_component", path="car.sldprt", position=[22, 6, 3], rotation=[0, 0, 12])
            m = math.radians(12)
            ends = ["vertex@car-1/22,6,3", f"vertex@car-1/{22 + 40 * math.cos(m)},{6 + 40 * math.sin(m)},3"]
            on = await c.call("add_mate", type="path", refs=[ends[0], f"sketch:{way}"], path_orientation="tangent", forward=ends[1], up="plane:Front")
            assert on["forward_length_mm"] == 40 and on["tangent_error_deg"] < 0.05 and on["off_path_mm"] < 0.001 and on["fit_deviation_mm"] < 0.02, on
            assert on["roll"] == "held" and len(on["mates"]) == 3 and len(on["curves"]) == 2 and "warning" not in on
            assert on["vertex_at_mm"][1:] == pytest.approx([0, 0], abs=1e-3) and (await placed(c, "car-1")).get("rotation_deg", [0, 0, 0]) == pytest.approx([0, 0, 0], abs=0.05)
            assert (await placed(c, "car-1"))["constrained"] == "under"
            # led along: on the line 0 deg, in the bend as far as the bend has turned, back and forth
            x = on["vertex_at_mm"][0]
            lead = (await c.call("add_mate", type="distance", refs=[f"vertex@car-1/{x},0,0", "plane:Right"], distance=x))["mate"]
            ride = await c.call("motion_range", drive={"mate": lead, "values": [x + 20, 90, 100, 120, 150, 180, 150, 95]}, report=["car-1"])
            seen = [(s["value"], abs(s["components"]["car-1"]["turned_deg"])) for s in ride["steps"]]
            assert all(turned == pytest.approx(math.degrees(math.asin(max(0, v - 100) / 100)), abs=0.05) for v, turned in seen) and len(seen) == 8, ride
            assert ride["returned_to_start"] and "warning" not in ride
            await c.call("feature_action", features=[lead, *on["mates"]], action="delete")
            # both corners on the bend: a chord of 40 on R 100; no plane that holds it upright
            t = math.radians(50)
            spot = [100 + 100 * math.sin(t), 100 - 100 * math.cos(t), 0]
            await c.call("edit_component", components=["car-1"], action="move", position=spot, rotation=[0, 0, 60])
            ends = [f"vertex@car-1/{spot[0]},{spot[1]},0", f"vertex@car-1/{spot[0] + 20},{spot[1] + 40 * math.sin(math.radians(60))},0"]
            two = await c.call("add_mate", type="path", refs=[ends[0], f"sketch:{way}"], path_orientation="two_point", forward=ends[1])
            assert two["angle_to_tangent_deg"] == pytest.approx(11.537, abs=0.01) and two["mid_offset_mm"] == pytest.approx(2.0204, abs=2e-3) and two["roll"] == "free", two
            await c.call("feature_action", features=two["mates"], action="delete")
            # upright, and down the bend over the joint to the line: the front corner is where a circle of 40 about the rear one meets the path
            await c.call("edit_component", components=["car-1"], action="move", position=spot, rotation=[0, 0, 60])
            two = await c.call("add_mate", type="path", refs=[ends[0], f"sketch:{way}"], path_orientation="two_point", forward=ends[1], up="plane:Front")
            assert two["angle_to_tangent_deg"] == pytest.approx(11.537, abs=0.01) and two["roll"] == "held", two
            x, y, _ = two["vertex_at_mm"]
            lead = (await c.call("add_mate", type="distance", refs=[f"vertex@car-1/{x},{y},0", "plane:Right"], distance=x))["mate"]
            ride = await c.call("motion_range", drive={"mate": lead, "values": [160, 140, 120, 105, 95, 80, 65, 50, 65, 80, 95, 110, 130, 150]}, report=["car-1"])

            def heading(v: float) -> float:
                if v <= 60:
                    return 0
                rear = [v, 0 if v <= 100 else 100 - math.sqrt(100**2 - (v - 100) ** 2)]
                far = math.dist(rear, [100, 100])
                return math.degrees(math.atan2(100 - rear[1], 100 - v) - math.acos((far**2 + 40**2 - 100**2) / (2 * far * 40)))

            seen = [(s["value"], abs(s["components"]["car-1"]["turned_deg"])) for s in ride["steps"]]
            assert all(turned == pytest.approx(heading(x) - heading(v), abs=0.05) for v, turned in seen) and len(seen) == 14, ride
            assert ride["returned_to_start"] and "warning" not in ride
            # a corner of 10 deg has no tangent
            sharp = await draw("Front", {"type": "polyline", "points": [[0, 300], [100, 300], [200, 300 + 100 * math.tan(math.radians(10))]]})
            before = await names(c, "ProfileFeature", "3DProfileFeature"), await places(c), (await c.call("list_mates"))["count"]
            await c.call("insert_component", path="car.sldprt", position=[22, 306, 3])
            ends = ["vertex@car-2/22,306,3", "vertex@car-2/62,306,3"]
            assert "corner of 10.0 deg" in await c.fails("add_mate", type="path", refs=[ends[0], f"sketch:{sharp}"], path_orientation="tangent", forward=ends[1])
            assert "forward=" in await c.fails("add_mate", type="path", refs=[ends[0], f"sketch:{sharp}"], path_orientation="tangent")
            assert await names(c, "ProfileFeature", "3DProfileFeature") == before[0] and (await c.call("list_mates"))["count"] == before[2]
            assert (await placed(c, "car-2"))["origin_mm"] == [22, 306, 3] and not (await c.call("list_features"))["rebuild_errors"]
            # on the Top plane a sketch has its own coordinates: y there is -z here
            flat = await draw("Top", {"type": "line", "from": [0, 0], "to": [100, 0]}, bend)
            await c.call("edit_component", components=["car-2"], action="move", position=[120, 4, -8])
            level = await c.call("add_mate", type="path", refs=["vertex@car-2/120,4,-8", f"sketch:{flat}"], path_orientation="tangent", forward="vertex@car-2/160,4,-8", up="plane:Top")
            vx, vy, vz = level["vertex_at_mm"]
            assert vy == pytest.approx(0, abs=1e-3) and math.hypot(vx - 100, abs(vz) - 100) == pytest.approx(100, abs=2e-3) and level["tangent_error_deg"] < 0.05 and vx > 100, level
            # with stops of its own it goes only so far, although SolidWorks calls it fully constrained
            stop = (await c.call("add_mate", type="limit_distance", refs=[f"vertex@car-2/{vx},{vy},{vz}", "plane:Right"], distance=vx, minimum=vx - 10, maximum=vx + 10))["mate"]
            await c.call("feature_action", features=level["mates"], action="delete")
            ends = [f"vertex@car-2/{vx},{vy},{vz}", f"vertex@car-2/{vx + 0.4 * (100 + vz)},{vy},{vz - 0.4 * (vx - 100)}"]
            level = await c.call("add_mate", type="path", refs=[ends[0], f"sketch:{flat}"], path_orientation="tangent", forward=ends[1], up="plane:Top")
            assert f"car-2 goes along the path only as far as {stop} lets it" in level["warning"] and "cannot move" not in level["warning"], level
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_a_follower_of_an_edge(tmp_path: Path):
    """The rim of a disc of R 100 as the path: a chord of 40 on it, and a tangent to it."""

    async def body(c: Session):
        await part(c, "disc.sldprt", [{"type": "circle", "center": [0, 0], "radius": 100}], 20)
        await part(c, "car.sldprt", [rectangle((0, 0), (40, 20))], 16)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="disc.sldprt", position=[0, 0, 0], fix=True)
            await c.call("insert_component", path="car.sldprt", positions=[[0, 100, 20], [0, 100, 60]])
            two = await c.call("add_mate", type="path", refs=["vertex@car-1/0,100,20", "edge@disc-1/100,0,20"], path_orientation="two_point", forward="vertex@car-1/40,100,20")
            assert two["angle_to_tangent_deg"] == pytest.approx(11.537, abs=0.01) and two["mid_offset_mm"] == pytest.approx(2.0204, abs=2e-3), two
            on = await c.call("add_mate", type="path", refs=["vertex@car-2/0,100,60", "edge@disc-1/100,0,0"], path_orientation="tangent", forward="vertex@car-2/40,100,60")
            assert math.hypot(*on["vertex_at_mm"][:2]) == pytest.approx(100, abs=1e-3) and on["vertex_at_mm"][2] == pytest.approx(0, abs=1e-3) and on["tangent_error_deg"] < 0.05, on
            # a disc inside a sub-assembly stands as still as that
            await c.call("insert_component", path="disc.sldprt", position=[500, 0, 0])
            kit = (await c.call("subassembly", action="form", components=["disc-2"], name="Kit"))["subassembly"]
            disc = next(n for n in await places(c) if n.startswith(f"{kit}/"))
            await c.call("insert_component", path="car.sldprt", position=[500, 100, 20])
            ride = {"type": "path", "refs": ["vertex@car-3/500,100,20", f"edge@{disc}/600,0,20"], "path_orientation": "tangent", "forward": "vertex@car-3/540,100,20"}
            assert f"Fix {kit} first" in await c.fails("add_mate", **ride)
            for plane in ("Top", "Front"):
                await c.call("add_mate", type="coincident", refs=[f"plane:{kit}/{plane}", f"plane:{plane}"])
            x = (await placed(c, kit))["origin_mm"][0]
            stop = (await c.call("add_mate", type="limit_distance", refs=[f"plane:{kit}/Right", "plane:Right"], distance=x, minimum=x, maximum=x + 10))["mate"]
            assert f"belongs to {kit}, which {stop} may let move" in (await c.call("add_mate", **ride))["warning"]
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_explode_steps_turn_about_a_leaning_edge(tmp_path: Path):
    """50 mm out along an edge that leans 30 deg, with a quarter turn about the middle of the block's section, right-handed about the way it goes."""

    async def body(c: Session):
        await part(c, "bar.sldprt", [rectangle((0, 0), (40, 20))], 16)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="bar.sldprt", position=[0, 0, 0], fix=True)
            await c.call("insert_component", path="bar.sldprt", position=[100, 100, 0], rotation=[0, 0, 30])
            start = await places(c)
            x, y = (math.cos(math.radians(30)), 0.5), (-0.5, math.cos(math.radians(30)))
            mid = [100 + 20 * x[0] + 20 * y[0], 100 + 20 * x[1] + 20 * y[1], 16]
            edge = next(e for e in (await c.call("list_edges", component="bar-2"))["edges"] if math.dist(e["mid"], mid) < 0.01)
            back = 1 if edge["end"][0] < edge["start"][0] else -1  # the distance that goes against the bar's own x
            step = {"components": ["bar-2"], "direction": f"edge@bar-2/{','.join(str(v) for v in edge['mid'])}", "distance": 50 * back, "rotate": 90}
            out = await c.call("exploded_view", steps=[step])
            # -50 x + 2 y + 18 z: the corner lies (-10, -8) from the middle of the section, and (-8, 10) after the turn
            assert out["moved_mm"]["bar-2"] == pytest.approx([-44.301, -23.268, 18], abs=2e-3), out
            assert out["steps_added"][0]["measured"]["bar-2"] == {"moved_mm": 50 * back, "turned_deg": pytest.approx(90 * back, abs=0.01)}
            await c.call("exploded_view", show=False)
            assert same_places(start, await places(c))
            more = await c.call("exploded_view", steps=[{**step, "distance": 0, "rotate": -90}])  # turned back in place, 50 mm out
            assert more["moved_mm"]["bar-2"][:2] != [0, 0] and abs(more["moved_mm"]["bar-2"][2]) < 40 and (await c.call("exploded_view", show=False))["exploded"] is False
            assert same_places(start, await places(c)) and not (await c.call("list_features"))["rebuild_errors"]
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_explode_steps_turn_about_faces(tmp_path: Path):
    """Bolts screwed out about their round faces, and plates turned about a flat face's normal: what SolidWorks takes as an axis, and
    whether several parts of one step turn together, was not known when this was written."""

    async def body(c: Session):
        await part(c, "bolt.sldprt", [circle(8)], 20)
        await part(c, "bar.sldprt", [rectangle((0, 0), (40, 20))], 16)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="bolt.sldprt", positions=[[0, 0, 0], [50, 0, 0]])
            await c.call("insert_component", path="bar.sldprt", position=[0, 100, 0])
            start = await places(c)
            out = await c.call("exploded_view", steps=[{"components": ["bolt-1"], "direction": "face@bolt-1/4,0,10", "distance": 30, "rotate": 90}])
            assert out["steps_added"][0]["measured"]["bolt-1"]["moved_mm"] == 30 and [abs(v) for v in out["moved_mm"]["bolt-1"]] == pytest.approx([0, 0, 30], abs=1e-3), out
            flat = await c.call("exploded_view", steps=[{"components": ["bar-1"], "direction": "face@bar-1/20,110,16", "distance": 25, "rotate": 90}])
            # about the middle (20, 10) of the bar the corner goes from (-20, -10) to (10, -20)
            assert flat["moved_mm"]["bar-1"] == pytest.approx([30, -10, 25], abs=1e-3), flat
            both = await c.call("exploded_view", steps=[{"components": ["bolt-1", "bolt-2"], "direction": "face@bar-1/20,110,41", "distance": 5, "rotate": 90}])
            assert both["steps_added"][0]["turned"] in ("together, about one axis", "each about an axis of its own"), both
            await c.call("exploded_view", show=False)
            assert same_places(start, await places(c))
        finally:
            await c.call("close_document")

    run(tmp_path, body)


async def rotor(c: Session) -> dict:
    """A rotor on a fixed shaft, and the motor for it."""
    await part(c, "shaft.sldprt", [circle(10)], 20)
    await part(c, "rotor.sldprt", [circle(40), circle(10)], 5)
    await c.call("new_document", kind="assembly")
    await c.call("insert_component", path="shaft.sldprt", fix=True)
    await c.call("insert_component", path="rotor.sldprt")
    await c.call("add_mate", type="concentric", refs=["face@rotor-1/5,0,2.5", "face@shaft-1/5,0,10"])
    await c.call("add_mate", type="coincident", refs=["face@rotor-1/15,0,0", "face@shaft-1/0,0,0"])
    return {"face": "face@rotor-1/20,0,2.5"}


def test_motors_that_swing_and_move(tmp_path: Path):
    """The motors SolidWorks has a law for: a swing from the start and back, and a travel in a given time, either way round."""

    async def body(c: Session):
        motor = await rotor(c)
        try:
            start = await places(c)
            assert "they would jump" in await c.fails("motion_study", motors=[{**motor, "formula": "5*cos(t)"}])
            swinging = [{**motor, "oscillate": {"travel": 30, "frequency": 1}}]
            swing = await c.call("motion_study", motors=swinging, times=[0.25, 1.0])
            rows = [r["motors"][0] for r in swing["results"]]
            # the mean of the law at the last two frames of 1/160 s: (14.411 + 15) / 2 and (0.012 + 0) / 2
            assert [r["law_deg"] for r in rows] == [15, 0] and [r["reached_deg"] for r in rows] == pytest.approx([14.706, 0.006], abs=0.01) and "motor_note" not in swing, swing
            assert "up to 1/320 s" in swing["law_note"]
            quick = await c.call("motion_study", motors=[{**motor, "oscillate": {"travel": 20, "frequency": 8}}], duration=0.5, times=[0.0625, 0.4375])
            assert [r["motors"][0]["reached_deg"] for r in quick["results"]] == pytest.approx([19.755] * 2, abs=0.1) and "motor_note" not in quick, quick
            # a new assembly has a study of its own, and the refused one made none
            assert [int(s["study"].split()[-1]) for s in (swing, quick)] == [2, 3], (swing["study"], quick["study"])
            move = {"by": 90, "start": 0.2, "duration": 0.5}
            there = await c.call("motion_study", motors=[{**motor, "move": move}], times=[0.2, 1.0])
            assert [r["motors"][0]["reached_deg"] for r in there["results"]] == pytest.approx([0, 90], abs=0.01) and not {"motor_note", "law_note"} & there.keys(), there
            for other in ({**motor, "move": move, "reverse": True}, {**motor, "move": {**move, "by": -90}}):
                back = await c.call("motion_study", motors=[other])
                axis, turned = (out["results"][-1]["components"]["rotor-1"] for out in (there, back))
                assert turned["turned_deg"] == pytest.approx(90, abs=0.01) and turned["axis"] == [-v + 0.0 for v in axis["axis"]], (other, back)
            assert same_places(start, await places(c)) and "warning" not in back
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_motors_that_follow_a_table_or_a_formula(tmp_path: Path):
    """A table that comes to rest, a formula, a swing to both sides and a slider, with no file left in the temporary folder."""

    async def body(c: Session):
        files = lambda: {f.name for f in Path(tempfile.gettempdir()).glob("motor_*.csv")}  # noqa: E731
        before = files()
        await part(c, "rail.sldprt", [rectangle((-50, -10), (50, 10))], 10, "plane:Top")
        await part(c, "slider.sldprt", [rectangle((0, 0), (10, 10))], 5, "plane:Top")
        motor = await rotor(c)
        try:
            rest = await c.call("motion_study", motors=[{**motor, "table": [[0, 0], [1, 10], [3, 10]]}], duration=3.0, times=[2.0, 3.0])
            assert [r["motors"][0]["reached_deg"] for r in rest["results"]] == pytest.approx([10, 10], abs=0.01) and "motor_note" not in rest, rest
            wave = await c.call("motion_study", motors=[{**motor, "formula": "25*sin(2*pi*t)"}], times=[0.25, 0.75])
            assert [r["motors"][0]["reached_deg"] for r in wave["results"]] == pytest.approx([25, -25], abs=0.05) and not {"motor_note", "law_note"} & wave.keys(), wave
            both = await c.call("motion_study", motors=[{**motor, "oscillate": {"amplitude": 25, "frequency": 1}}], duration=0.25)
            assert both["results"][0]["motors"][0]["reached_deg"] == pytest.approx(25, abs=0.05), both
            await c.call("insert_component", path="rail.sldprt", position=[0, 100, 0], fix=True)
            await c.call("insert_component", path="slider.sldprt", position=[-20, 110, 5])
            await c.call("add_mate", type="coincident", refs=["face@slider-1/-15,110,0", "face@rail-1/0,110,0"])
            await c.call("add_mate", type="coincident", refs=["face@slider-1/-15,112.5,5", "face@rail-1/0,105,10"], alignment="aligned")
            slide = await c.call("motion_study", motors=[{"face": "face@slider-1/-10,112.5,5", "kind": "linear", "move": {"by": 25, "duration": 0.75}}])
            u = 119 / 120  # what a linear motor drives stays at the mean of the law at the last two frames that moved it, 119/160 and 120/160 s
            left = 25 * (1 + u * u * (3 - 2 * u)) / 2
            assert slide["results"][0]["motors"][0]["reached_mm"] == pytest.approx(left, abs=0.005) and abs(slide["motor_laws"][0]["positive_direction"][0]) == 1, slide
            assert not {"motor_note", "law_note"} & slide.keys()
            assert abs(slide["results"][0]["components"]["slider-1"]["moved_mm"][0]) == pytest.approx(left, abs=0.01) and files() == before
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_parts_fall_land_and_slide_to_a_stop(tmp_path: Path):
    """h = g t2 / 2 along an axis and square onto a face, a landing and a slide stopped by another part at sqrt(2 s / a); what cannot be told is refused."""

    async def body(c: Session):
        await part(c, "plate.sldprt", [rectangle((-100, -10), (100, 0))], 100)
        await part(c, "cube.sldprt", [rectangle((-10, -10), (10, 10))], 20)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="plate.sldprt", position=[0, 0, -50], fix=True)
            await c.call("insert_component", path="plate.sldprt", position=[600, 0, 0], rotation=[0, 0, 30], fix=True)
            await c.call("insert_component", path="cube.sldprt", positions=[[60, 110, -10], [-60, 110, -10], [300, 0, 0]])
            await c.call("insert_component", path="cube.sldprt", position=[400, 0, 0], fix=True)
            for plane in ("Top", "Front"):  # the third is led along x, 80 mm short of the fourth
                await c.call("add_mate", type="coincident", refs=[f"plane:cube-3/{plane}", f"plane:{plane}"])
            start = await places(c)
            fall = lambda t: 9806.65 * t * t / 2  # noqa: E731
            land = {"contacts": [["cube-1", "plate-1"]]}
            assert "Contacts only stop what moves" in await c.fails("motion_study", **land)
            assert "Say which way is down" in await c.fails("motion_study", gravity={"direction": "y"}, **land)
            assert "all fixed" in await c.fails("motion_study", gravity={"direction": "-y"}, contacts=[["plate-1", "cube-4"]])
            down = await c.call("motion_study", gravity={"direction": "-y"}, **land, duration=0.5, times=[0.1, 0.3, 0.5])
            first, second = ([r["components"][n] for r in down["results"]] for n in ("cube-1", "cube-2"))
            # the solver takes 1/1280 s a step, with the speed at the end of each: n (n + 1) / n2 of the fall by hand, 0.8 % at 0.1 s and 0.16 % at 0.5 s
            assert [r["moved_mm"][1] for r in second] == pytest.approx([-fall(t) * (1 + 1 / 1280 / t) for t in (0.1, 0.3, 0.5)], rel=2e-4), down
            assert [r["moved_mm"][1] for r in first] == pytest.approx([-fall(0.1), -100, -100], abs=0.45), down
            touch = down["contacts"][0]
            assert touch["start_gap_mm"] == pytest.approx(100, abs=1e-3) and math.sqrt(0.2 / 9.80665) - 1e-3 < touch["touched_at_s"] < math.sqrt(0.2 / 9.80665) + 0.013, touch
            assert [r["contacts"][0]["gap_mm"] for r in down["results"]] == pytest.approx([100 - fall(0.1), 0, 0], abs=0.45) and down["fell_freely"] == ["cube-2"]
            assert "cube-3" not in down["results"][2]["components"] and int(down["study"].split()[-1]) == 2, down  # a new assembly has one, and the refused ones made none
            # square onto a face that leans by 30 deg: half of g along x, which leads the third part 80 mm to its stop in 0.1806 s
            lean = await c.call("motion_study", gravity={"direction": "face@plate-2/600,0,50"}, contacts=[["cube-3", "cube-4"]], duration=0.4, times=[0.1, 0.4])
            assert lean["gravity"] == {"pulls": pytest.approx([0.5, -math.sqrt(0.75), 0], abs=1e-5), "strength": 9.80665}
            slid, free = ([r["components"][n]["moved_mm"] for r in lean["results"]] for n in ("cube-3", "cube-1"))
            assert slid == [pytest.approx([fall(0.1) / 2, 0, 0], abs=0.25), pytest.approx([80, 0, 0], abs=0.2)], lean
            assert free[1] == pytest.approx([fall(0.4) / 2, -fall(0.4) * math.sqrt(0.75), 0], rel=0.003, abs=0.01)
            assert math.sqrt(0.16 / 4.903325) - 1e-3 < lean["contacts"][0]["touched_at_s"] < math.sqrt(0.16 / 4.903325) + 0.013, lean
            # a part that stands 5 mm deep in another
            await c.call("insert_component", path="cube.sldprt", position=[0, 5, -10])
            assert "overlap by 2000 mm3" in await c.fails("motion_study", gravity={"direction": "-y"}, contacts=[["cube-5", "plate-1"]])
            after = await places(c)
            after.pop("cube-5")
            assert same_places(start, after) and "warning" not in down.keys() | lean.keys()
            assert all("no material on cube.sldprt:" in r["mass_warning"].lower() for r in (down, lean)), (down, lean)  # nor on the plates, which are fixed: their mass does nothing
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_a_pendulum_and_parts_on_springs(tmp_path: Path):
    """The period of a rod on a pin, the stretch of a spring under a weight, at rest and let go; a motor that pushes a part against a spring."""

    async def body(c: Session):
        steel = "Plain Carbon Steel"
        await part(c, "pin.sldprt", [circle(8)], 40)
        await part(c, "rod.sldprt", [rectangle((-5, -100), (5, 8)), circle(8)], 10, material=steel)
        await part(c, "beam.sldprt", [rectangle((-20, -20), (20, 20)), circle(6)], 10, "plane:Top")
        await part(c, "weight.sldprt", [circle(20)], 20, "plane:Top", steel)
        await part(c, "cube.sldprt", [rectangle((-10, -10), (10, 10))], 20, material=steel)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="pin.sldprt", position=[0, 0, -20], fix=True)
            await c.call("insert_component", path="rod.sldprt", rotation=[0, 0, 10])
            k = math.radians(10)
            await c.call("add_mate", type="concentric", refs=["face@pin-1/4,0,15", f"face@rod-1/{4 * math.cos(k):.6f},{4 * math.sin(k):.6f},5"])
            await c.call("add_mate", type="coincident", refs=["plane:rod-1/Front", "plane:Front"])
            await c.call("insert_component", path="beam.sldprt", positions=[[200, 100, 0], [300, 100, 0]], fix=True)
            await c.call("insert_component", path="weight.sldprt", positions=[[200, 0, 0], [300, 0, 0]])
            await c.call("insert_component", path="cube.sldprt", positions=[[0, 300, 0], [40, 300, 0]])
            await c.call("insert_component", path="cube.sldprt", position=[120, 300, 0], fix=True)
            for i in (1, 2):
                for plane in ("Top", "Front"):
                    await c.call("add_mate", type="coincident", refs=[f"plane:cube-{i}/{plane}", f"plane:cube-3/{plane}"])
            start = await places(c)
            # the rod by hand, over its thickness and density: a rectangle of 10 x 108 whose middle is 46 mm below the pin, less the hole
            area, hole = 1080, 16 * math.pi
            inertia, moment = area * ((10**2 + 108**2) / 12 + 46**2) - hole * 8**2 / 8, area * 46  # mm4, mm3
            period = 2 * math.pi * math.sqrt(inertia / (9806.65 * moment)) * (1 + k * k / 16)
            assert period == pytest.approx(0.5215, abs=1e-4)
            weight = math.pi * 100 * 20 * 7.8e-6 * 9.80665  # N
            stretch = weight / 0.02  # mm: 24.03
            up = [[f"edge@beam-{i}/{x + 3},100,0", f"edge@weight-{i}/{x + 10},20,0"] for i, x in ((1, 200), (2, 300))]  # 80 mm
            times = [0.05, 0.1, 0.15, 0.3, 0.6, 0.9, 1.0]
            out = await c.call("motion_study", gravity={"direction": "-y"}, duration=1.0, times=times, springs=[
                {"between": up[0], "stiffness": 0.02, "free_length": 80 - stretch}, {"between": up[1], "stiffness": 0.02, "free_length": 80}])
            swung = [r["components"]["rod-1"]["turned_deg"] for r in out["results"]]
            assert swung == pytest.approx([10 - 10 * math.cos(2 * math.pi * t / period) for t in times], abs=0.15), (swung, period)
            assert all(math.dist(r["components"]["rod-1"]["moved_mm"], (0, 0, 0)) < 0.01 for r in out["results"])
            rest = [r["springs"][0] for r in out["results"]]
            assert [r["length_mm"] for r in rest] == pytest.approx([80] * 7, abs=0.05) and [r["force_n"] for r in rest] == pytest.approx([weight] * 7, abs=0.002), out
            # let go at its free length it goes twice as far, in half of 2 pi sqrt(m / k)
            swing = math.pi * math.sqrt(weight / 9.80665 / 20)
            told = out["springs"][1]
            assert swing == pytest.approx(0.1555, abs=1e-4) and told["longest_mm"] == pytest.approx(80 + 2 * stretch, abs=1) and told["shortest_mm"] == pytest.approx(80, abs=0.01), out
            assert out["results"][2]["springs"][1]["length_mm"] == pytest.approx(80 + stretch * (1 - math.cos(math.pi * 0.15 / swing)), abs=1)
            assert not {"springs_warning", "mass_warning", "fell_freely", "warning"} & out.keys() and "two, which add up to it" in out["loads_note"]
            # 40 mm/s over a gap of 20 mm, then 20 mm more against a spring of 60 mm
            ends = ["vertex@cube-2/50,310,20", "vertex@cube-3/110,310,20"]
            assert "a spring ends at 'vertex@" in await c.fails("motion_study", springs=[{"between": [ends[0], "face@cube-3/110,300,10"], "stiffness": 0.5, "free_length": 60}])
            push = await c.call("motion_study", motors=[{"face": "face@cube-1/10,300,10", "kind": "linear", "speed": 40}], contacts=[["cube-1", "cube-2"]],
                                springs=[{"between": ends, "stiffness": 0.5, "free_length": 60}], times=[0.4, 1.0])
            row = [r["components"] for r in push["results"]]
            assert "cube-2" not in row[0] or math.dist(row[0]["cube-2"]["moved_mm"], (0, 0, 0)) < 0.05, push
            assert [row[1][n]["moved_mm"][0] for n in ("cube-1", "cube-2")] == pytest.approx([40, 20], abs=0.3) and "cube-3" not in row[1], push
            assert push["contacts"][0]["touched_at_s"] == pytest.approx(0.5, abs=0.01) and push["results"][1]["springs"][0]["force_n"] == pytest.approx(-10, abs=0.15), push
            assert same_places(start, await places(c)) and not {"warning", "springs_warning", "gravity", "contacts_warning"} & push.keys()
            # 49 g on a spring: (1.7 x 1280)2 x 0.049 kg is 232 N/mm
            stiff = await c.call("motion_study", springs=[{"between": up[0], "stiffness": 1000, "free_length": 80}], duration=0.05)
            assert stiff["springs_warning"].startswith("springs[0] (1000 N/mm, where about 230 is the most): too stiff for the mass"), stiff
            # pulled to the side the rod swings against a corner at (50, -60): 50 cos a - 60 sin a = 5 (half its width) at 36.14 deg, from 10
            await c.call("insert_component", path="cube.sldprt", position=[60, -50, -5], fix=True)
            stop = await c.call("motion_study", gravity={"direction": "+x"}, contacts=[["rod-1", "cube-4"]], duration=0.4, times=[0.2, 0.4])
            assert [r["components"]["rod-1"]["turned_deg"] for r in stop["results"]] == pytest.approx([26.14] * 2, abs=0.15) and "contacts_warning" not in stop, stop
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_a_motor_that_meets_another_part(tmp_path: Path):
    """An arm driven against a corner at (-50, -60): 50 cos a - 60 sin a = 5, half its width, at 36.14 deg. A loose part is knocked away and a fixed one stops it; a hidden
    part, which contact ignores, and a pull that would turn with the arm are refused."""

    async def body(c: Session):
        await part(c, "pin.sldprt", [circle(8)], 40)
        await part(c, "rod.sldprt", [rectangle((-5, -100), (5, 8)), circle(8)], 10)
        await part(c, "cube.sldprt", [rectangle((-10, -10), (10, 10))], 20)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="pin.sldprt", position=[0, 0, -20], fix=True)
            await c.call("insert_component", path="rod.sldprt")
            await c.call("add_mate", type="concentric", refs=["face@pin-1/4,0,15", "face@rod-1/4,0,5"])
            await c.call("add_mate", type="coincident", refs=["plane:rod-1/Front", "plane:Front"])
            await c.call("insert_component", path="cube.sldprt", position=[-60, -50, -5])
            start = await places(c)
            drive = {"face": "face@rod-1/4,0,5", "kind": "rotary"}
            meet = {"motors": [{**drive, "rpm": 60}], "contacts": [["rod-1", "cube-1"]]}  # 360 deg/s: they meet at 0.1004 s
            knocked = await c.call("motion_study", **meet, duration=0.25, times=[0.0777, 0.25])
            first, last = knocked["results"]
            assert first["solved_time_s"] == pytest.approx(99 / 1280, abs=1e-6) and first["components"]["rod-1"]["turned_deg"] == pytest.approx(360 * 99 / 1280, abs=0.02), knocked
            assert 36.14 / 360 < knocked["contacts"][0]["touched_at_s"] <= 36.14 / 360 + 1 / 160 and last["components"]["rod-1"]["turned_deg"] == pytest.approx(90, abs=1), knocked
            assert math.dist(last["components"]["cube-1"]["moved_mm"], (0, 0, 0)) > 20 and not {"motor_note", "contacts_warning", "warning"} & knocked.keys(), knocked
            await c.call("edit_component", components=["cube-1"], action="hide")
            assert "cube-1 is hidden, and Basic Motion lets parts go through" in await c.fails("motion_study", **meet)
            await c.call("edit_component", components=["cube-1"], action="show")
            assert "rod-1 had turned at 0." in await c.fails("motion_study", motors=meet["motors"], gravity={"direction": "face@rod-1/0,8,5"}, duration=0.1)
            await c.call("edit_component", components=["cube-1"], action="fix")
            for motor in (meet["motors"][0], {**drive, "move": {"by": 72, "duration": 0.2}}):
                held = await c.call("motion_study", motors=[motor], contacts=meet["contacts"], duration=0.2)
                turned = held["results"][0]["components"]["rod-1"]["turned_deg"]
                assert "contacts_warning" in held or turned == pytest.approx(36.14, abs=3), held  # Basic Motion holds an arm that is pushed on, or lets it through
                assert "motors[0] " in held["motor_note"] and "runs on against a part in contact" in held["motor_note"] and "cube-1" not in held["results"][0]["components"], held
            assert held["results"][0]["motors"] == [{"motor": 0, "law_deg": 72, "reached_deg": pytest.approx(turned, abs=0.01)}], held
            assert same_places(start, await places(c)) and "warning" not in held
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_contact_with_parts_of_sub_assemblies(tmp_path: Path):
    """What lands on a part of a fixed sub-assembly, and a sub-assembly that lands itself; one file inside and beside it is refused, a sheet that falls through is told."""

    async def body(c: Session):
        await part(c, "plate.sldprt", [rectangle((-200, -10), (200, 0))], 100)
        await part(c, "cube.sldprt", [rectangle((-10, -10), (10, 10))], 20)
        await part(c, "foot.sldprt", [rectangle((-15, -10), (15, 10))], 30)
        await part(c, "sheet.sldprt", [rectangle((-10, 0), (10, 1))], 20)
        for name, inner, at in (("table", "plate", [0, 0, -50]), ("cart", "foot", [30, 10, -15])):
            await c.call("new_document", kind="assembly")
            await c.call("insert_component", path=f"{inner}.sldprt", position=at, fix=True)
            await c.call("save_document", path=f"{name}.sldasm")
            await c.call("close_document")
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="table.sldasm", fix=True)
            await c.call("insert_component", path="cart.sldasm", position=[0, 120, 0])
            await c.call("insert_component", path="cube.sldprt", position=[-60, 110, -10])
            await c.call("insert_component", path="sheet.sldprt", position=[-140, 400, -10])
            await c.call("insert_component", path="plate.sldprt", position=[0, -500, -50], fix=True)
            start = await places(c)
            down = {"gravity": {"direction": "-y"}, "duration": 0.4}
            assert "table-1/plate-1 and plate-1 are of one file" in await c.fails("motion_study", **down, contacts=[["cube-1", "table-1"], ["cube-1", "plate-1"]])
            out = await c.call("motion_study", **down, contacts=[["table-1", "cart-1", "cube-1"], ["table-1/plate-1", "sheet-1"]])
            moved = {n: r["moved_mm"][1] for n, r in out["results"][0]["components"].items()}
            assert [moved["cart-1"], moved["cube-1"]] == pytest.approx([-120, -100], abs=0.35), out
            assert [x["between"] for x in out["contacts"]] == [["table-1", "cart-1"], ["table-1", "cube-1"], ["cart-1", "cube-1"], ["table-1/plate-1", "sheet-1"]]
            # 400 mm: 2.8 m/s, twice its thickness in a step of the solver
            assert moved["sheet-1"] == pytest.approx(-784.5, abs=3) and "sheet-1 met at 2." in out["contacts_warning"] and "cube-1" not in out["contacts_warning"], out
            assert same_places(start, await places(c)) and "warning" not in out
        finally:
            await c.call("close_document")

    run(tmp_path, body)
