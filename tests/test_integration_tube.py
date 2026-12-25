"""Tube runs and manufacturability checks against a real SolidWorks: volumes, bend tables and measured distances worked out by hand."""

from __future__ import annotations

from math import pi
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()

RUN = [[0, 0, 0], [0, 0, 200], [150, 0, 200], [150, 120, 200], [150, 120, 50]]
LENGTH = 170 + 90 + 60 + 120 + 3 * 15 * pi  # straights between bends of 90 degrees at radius 30
TABLE = [(170, 0, 90, 30), (90, 90, 90, 30), (60, -90, 90, 30)]
BACK = [(120, 0, 90, 30), (60, -90, 90, 30), (90, 90, 90, 30)]  # the same tube from its other end


def _rows(out: dict) -> list[tuple]:
    return [(b["straight_before_mm"], b["rotation_deg"], b["angle_deg"], b["radius_mm"]) for b in out["bends"]]


def _same(out: dict, table: list[tuple]) -> bool:
    got = _rows(out)
    return len(got) == len(table) and all(a == pytest.approx(b, abs=1e-3) for a, b in zip(got, table))


async def _names(c: Session) -> list[str]:
    return [f["name"] for f in (await c.call("list_features"))["features"]]


def test_tube_run_and_its_table_from_the_model_and_from_a_step_file(tmp_path: Path):
    """A hollow and a solid run in one part, each a body of its own; the bend table read back from the body, from either end,
    and from a STEP file of it; a run that cannot be made leaves the part as it was."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            made = await c.call("tube_route", points=RUN, bend_radius=30, diameter=14, wall=1, export="run.csv")
            area = pi / 4 * (14**2 - 12**2)
            assert made["volume_mm3"] == pytest.approx(area * LENGTH, abs=0.05) and made["developed_length_mm"] == pytest.approx(LENGTH, abs=1e-3)
            assert _same(made, TABLE) and "bend 3,150.0,120.0,200.0,60.0,-90.0,90.0,30.0" in (tmp_path / "run.csv").read_text()
            assert (await c.call("measure", refs=["face@6.5,0,0"]))["area_mm2"] == pytest.approx(area, abs=1e-3)  # the wall lies inside 14 mm
            assert (await c.call("bounding_box"))["min"] == pytest.approx([-7, -7, 0], abs=1e-3)
            before = await _names(c)
            assert "too large" in await c.fails("tube_route", points=RUN, bend_radius=80, diameter=14)
            assert await _names(c) == before

            read = await c.call("tube_route", action="table")
            assert read["body"] == made["body"] and _same(read, TABLE if read["xyz"][0] == pytest.approx([0, 0, 0], abs=1e-3) else BACK)
            far = await c.call("tube_route", action="table", points=[[150, 120, 50]])
            assert _same(far, BACK) and far["last_straight_mm"] == pytest.approx(170, abs=1e-3)
            assert (far["outside_diameter_mm"], far["wall_mm"]) == (pytest.approx(14, abs=1e-3), pytest.approx(1, abs=1e-3))

            rod = await c.call("tube_route", points=[[300, 0, 0], [300, 0, 200], [450, 0, 200]], bend_radius=40, diameter=12)
            assert rod["volume_mm3"] == pytest.approx(36 * pi * (160 + 110 + 20 * pi), abs=0.05) and rod["wall_mm"] is None
            assert {b["name"] for b in (await c.call("list_bodies"))["bodies"]} == {made["body"], rod["body"]}
            assert "say which is the tube" in await c.fails("tube_route", action="table")
            await c.call("delete_body", bodies=[f"body:{rod['body']}"])
            await c.call("save_document", path="run.sldprt")
            await c.call("export", path="run.step")
            await c.call("close_document")

            await c.call("import_file", path="run.step")
            step = await c.call("tube_route", action="table", points=[[0, 0, 0]])
            assert _same(step, TABLE) and step["wall_mm"] == pytest.approx(1, abs=1e-3) and step["developed_length_mm"] == pytest.approx(LENGTH, abs=5e-3)
            assert "warnings" not in step
            # a socket on its end, 15 mm long and 20 mm wide with the bore of the tube, is not the tube's outside
            await _drawn(c, "face@6.5,0,0", *({"type": "circle", "center": [0, 0, 0], "radius": r} for r in (10, 6)))
            await c.call("extrude", depth=15)
            ended = await c.call("tube_route", action="table", points=[[0, 0, -15]])
            assert _same(ended, [(185, *TABLE[0][1:]), *TABLE[1:]]) and (ended["outside_diameter_mm"], ended["wall_mm"]) == (pytest.approx(14, abs=1e-3), pytest.approx(1, abs=1e-3))
            assert ended["developed_length_mm"] == pytest.approx(LENGTH + 15, abs=5e-3) and "20 mm across over 15 mm" in " ".join(ended["warnings"])
        finally:
            await c.call("close_document")

    run(tmp_path, body)


async def _drawn(c: Session, on: str, *entities: dict) -> None:
    await c.call("start_sketch", on=on)
    await c.call("sketch", coords="model", entities=list(entities))
    await c.call("finish_sketch")


def _broken(out: dict) -> dict[str, list[tuple]]:
    got: dict[str, list[tuple]] = {}
    for f in out["findings"]:
        got.setdefault(f["rule"], []).append((f["severity"], pytest.approx(f["value"], abs=2e-3), f["limit"]))
    return got


def test_sheet_metal_part_against_shop_limits(tmp_path: Path):
    """An angle of 1.6 mm sheet with bends of 1.6 mm inside: distances from the line where the bend begins, 3.2 mm inside the
    outer size; a short flange, a small hole, the blank; and the part as it was afterwards."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await _drawn(c, "plane:Top", {"type": "rectangle", "corner1": [-50, 0, 30], "corner2": [50, 0, -30]})
            await c.call("sheet_metal_base", thickness=1.6, bend_radius=1.6)
            await c.call("edge_flange", edges=["edge@0,0,30"], length=20)  # inside face at z = 28.4, the bend begins at 26.8
            await _drawn(c, "face@0,0,0", {"type": "circle", "center": [30, 0, 18.9], "radius": 2.5})
            await c.call("extrude", cut=True, end="through_all")
            out = await c.call("dfm_check", process="sheet_metal")
            assert out["ok"] is False and out["findings"] == [] and out["incomplete"] == ["bend_radius_t"]  # no material, so no limit for the radius
            assert (await c.call("dfm_check", process="sheet_metal", limits={"bend_radius_t": 1}))["ok"] is True
            assert out["checked"]["hole_to_bend_t"]["tightest"] == {"value": pytest.approx(5.4, abs=2e-3), "limit": 4.0, "unit": "mm"}
            assert {k: v["measured"] for k, v in out["checked"].items()} == {"hole_to_bend_t": 1, "hole_diameter_t": 1, "hole_to_edge_t": 1, "edge_distance_d": 1, "web_t": 0, "flange_t": 2}  # both legs of an angle
            assert [(s["bends"], s["bend_radii_mm"], s["flat_regions"]) for s in out["sheets"]] == [(1, [1.6], 2)]
            assert any("no limit is known" in x for x in out["not_checked"])

            await _drawn(c, "face@0,0,0", {"type": "circle", "center": [-20, 0, 21.4], "radius": 2.5}, {"type": "circle", "center": [0, 0, 0], "radius": 0.6})
            await c.call("extrude", cut=True, end="through_all")
            await c.call("edge_flange", edges=["edge@0,0,-30"], length=3.4)  # 5 mm high outside
            tree, volume = await _names(c), (await c.call("mass_properties"))["volume_mm3"]
            out = await c.call("dfm_check", process="sheet_metal", limits={"bend_radius_t": 2.5})
            assert out["ok"] is False and _broken(out) == {
                "hole_to_bend_t": [("fail", 2.9, 4.0)], "hole_diameter_t": [("fail", 1.2, 1.6)], "flange_t": [("fail", 5.0, 6.4)], "bend_radius_t": [("fail", 1.6, 4.0)] * 2}
            at = {f["rule"]: await c.call("measure", refs=[f["at"]]) for f in out["findings"]}
            assert at["hole_to_bend_t"]["length_mm"] == pytest.approx(5 * pi, abs=1e-3) and at["hole_diameter_t"]["length_mm"] == pytest.approx(1.2 * pi, abs=1e-3)
            assert at["flange_t"]["area_mm2"] == pytest.approx(100 * 1.8, abs=0.01) and at["bend_radius_t"]["area_mm2"] == pytest.approx(100 * pi / 2 * 1.6, abs=0.01)
            mine = {"hole_to_bend_t": 1.8, "hole_diameter_t": 0.7, "flange_t": 3}
            await c.call("set_material", name="5052-H32")
            out = await c.call("dfm_check", process="sheet_metal", limits=mine)
            assert out["ok"] is True and out["findings"] == [] and "5052-H32" in out["checked"]["bend_radius_t"]["source"]

            out = await c.call("dfm_check", process="sheet_metal", limits=mine, stock=[90, 80], gauge_table="aluminum metric")
            blank = next(iter(out["blank_mm"].values()))
            bend = pi / 2 * (1.6 + 0.5 * 1.6)
            assert sorted(blank) == pytest.approx([60 - 2 * 3.2 + (20 - 1.6) + (3.4 - 1.6) + 2 * bend, 100], abs=0.01)
            assert [(f["rule"], f["limit"]) for f in out["findings"]] == [("stock", [90, 80]), ("gauge_thickness", [1.5, 1.2, 2.0])]
            assert (await c.call("dfm_check", process="sheet_metal", limits=mine, stock=[82, 100]))["ok"] is True
            assert await _names(c) == tree and (await c.call("mass_properties"))["volume_mm3"] == pytest.approx(volume) and (await c.call("flat_pattern"))["state"] == "formed"

            await _drawn(c, "plane:Top", {"type": "rectangle", "corner1": [10, 0, 24], "corner2": [20, 0, 40]})
            await c.call("extrude", cut=True, depth=10, end="midplane")  # a window over the bend, closed at both sides
            out = await c.call("dfm_check", process="sheet_metal", limits=mine)
            assert _broken(out) == {"hole_to_bend_t": [("warn", 0, 2.88)]} and "across the bend" in out["findings"][0]["what"]
            assert out["checked"]["flange_t"]["measured"] == 2 and "incomplete" not in out  # both flanges, the parted one as well
            await c.call("flat_pattern", action="flatten")
            assert "shown flat" in await c.fails("dfm_check", process="sheet_metal")
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_round_cover_and_a_link_of_sheet_metal(tmp_path: Path):
    """A round sheet has its edge around a hole, not beside it; in its STEP file the hole may come in two halves and is still no
    pocket with corners. A slot along a link, one thickness from the rounded ends, is not a pair of bends."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await _drawn(c, "plane:Top", {"type": "circle", "center": [0, 0, 0], "radius": 50})
            await c.call("sheet_metal_base", thickness=2, bend_radius=2)
            await _drawn(c, "face@0,0,0", {"type": "circle", "center": [20, 0, 0], "radius": 3})
            await c.call("extrude", cut=True, end="through_all")
            out = await c.call("dfm_check", process="sheet_metal")
            tight = {k: (v["tightest"]["value"], v["tightest"]["limit"]) for k, v in out["checked"].items() if v["measured"]}
            assert out["ok"] is True and out["findings"] == [] and "incomplete" not in out
            assert tight == {"hole_diameter_t": (6, 2), "hole_to_edge_t": (27, 4), "edge_distance_d": (30, 12)}
            await c.call("chamfer", distance=1, edges=["edge@23,0,0"])  # 8 mm wide on that side; the fastener fits the 6 mm
            out = await c.call("dfm_check", process="sheet_metal")
            tight = {k: (v["tightest"]["value"], v["tightest"]["limit"]) for k, v in out["checked"].items() if v["measured"]}
            assert out["ok"] is True and "incomplete" not in out and tight == {"hole_diameter_t": (6, 2), "hole_to_edge_t": (26, 4), "edge_distance_d": (30, 12)}
            await c.call("export", path="cover.step")
            await c.call("close_document")

            await c.call("import_file", path="cover.step")
            out = await c.call("dfm_check", process="machined")
            assert out["ok"] is True and out["checked"]["corner_depth_r"]["measured"] == 0 and out["checked"]["hole_depth_d"]["measured"] == 1
            assert out["checked"]["hole_depth_d"]["tightest"]["value"] == pytest.approx(1 / 6, abs=1e-3)
            await c.call("close_document")

            await c.call("new_document", kind="part")
            await _drawn(c, "plane:Top", {"type": "slot", "start": [0, 0, 0], "end": [60, 0, 0], "width": 10})
            await c.call("sheet_metal_base", thickness=2, bend_radius=2)
            await _drawn(c, "face@0,0,4.5", {"type": "slot", "start": [0, 0, 0], "end": [60, 0, 0], "width": 6})
            await c.call("extrude", cut=True, end="through_all")
            out = await c.call("dfm_check", process="sheet_metal")
            assert [(f["rule"], f["severity"], f["value"], f["limit"]) for f in out["findings"]] == [("hole_to_edge_t", "fail", pytest.approx(2, abs=3e-3), 4)]
            assert "incomplete" not in out and out["sheets"][0]["bends"] == 0 and out["checked"]["hole_diameter_t"]["tightest"]["value"] == pytest.approx(6, abs=5e-3)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_pocketed_block_as_a_machined_and_as_a_printed_part(tmp_path: Path):
    """A pocket of 97 x 40, 18 mm deep, in a block of 100 x 60 x 20: sharp corners, then corners of 5 mm; its floor as the
    roof of the part printed upside down; a deep hole across, whose upper quarter overhangs."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await _drawn(c, "plane:Top", {"type": "rectangle", "corner1": [-50, 0, 30], "corner2": [50, 0, -30]})
            await c.call("extrude", depth=20)
            await _drawn(c, "face@0,20,0", {"type": "rectangle", "corner1": [-48.5, 20, 20], "corner2": [48.5, 20, -20]})
            await c.call("extrude", cut=True, depth=18)
            assert "sheet metal" in await c.fails("dfm_check", process="sheet_metal")
            out = await c.call("dfm_check", process="machined", stock=[20, 60, 100])
            assert out["ok"] is False and _broken(out) == {"corner_depth_r": [("fail", 0, 3.0)] * 4}
            for f in out["findings"]:
                assert (await c.call("measure", refs=[f["at"]]))["length_mm"] == pytest.approx(18, abs=1e-3)
            assert [f["rule"] for f in (await c.call("dfm_check", process="machined", limits={"corner_depth_r": 1000}, stock=[100, 60, 19]))["findings"]] == ["corner_depth_r"] * 4 + ["stock"]

            up = await c.call("dfm_check", process="printed", up="+y")
            assert up["ok"] is True and up["findings"] == [] and list(up["stands_on_mm2"].values()) == [pytest.approx(6000)]
            down = await c.call("dfm_check", process="printed", up="-y", stock=[100, 60, 20])
            assert _broken(down) == {"overhang_deg": [("fail", 0, 45)]} and down["overhang_area_mm2"] == pytest.approx(97 * 40)
            assert list(down["stands_on_mm2"].values()) == [pytest.approx(6000 - 97 * 40)]
            assert (await c.call("measure", refs=[down["findings"][0]["at"]]))["area_mm2"] == pytest.approx(97 * 40)

            await c.call("fillet", radius=5, edges=[f"edge@{x},11,{z}" for x in (-48.5, 48.5) for z in (-20, 20)])
            out = await c.call("dfm_check", process="machined")
            assert out["ok"] is True and out["checked"]["corner_depth_r"] | {"source": ""} == {
                "measured": 4, "limit": 6.0, "source": "", "tightest": {"value": 5, "limit": 3, "unit": "mm"}}

            await _drawn(c, "face@50,10,25", {"type": "circle", "center": [50, 10, 25], "radius": 2.15})
            await c.call("extrude", cut=True, depth=30)  # along the wall of 10 mm beside the pocket
            out = await c.call("dfm_check", process="machined")
            assert _broken(out) == {"hole_depth_d": [("fail", 30 / 4.3, 5)]}
            assert (await c.call("measure", refs=[out["findings"][0]["at"]]))["area_mm2"] == pytest.approx(30 * 4.3 * pi, abs=0.01)
            assert (await c.call("dfm_check", process="machined", limits={"hole_depth_d": 7}))["ok"] is True
            roof = await c.call("dfm_check", process="printed", up="+y")
            assert [f["rule"] for f in roof["findings"]] == ["overhang_deg"]
            assert roof["overhang_area_mm2"] == pytest.approx(30 * 4.3 * pi / 4, rel=0.25)  # judged on the triangles it is shown with
            x, y, z = (float(v) for v in roof["findings"][0]["at"].removeprefix("face@").split(","))
            await c.call("set_material", name="PA12 SLS (generic)")
            powder = await c.call("dfm_check", process="printed", up="-y")
            assert powder["ok"] is True and powder["findings"] == [] and "powder bed of PA12 SLS" in powder["not_checked"][0]
            assert y > 11.5 and (y - 10) ** 2 + (z - 25) ** 2 == pytest.approx(2.15**2, abs=0.01)  # the top of the hole, not its bottom
        finally:
            await c.call("close_document")

    run(tmp_path, body)
