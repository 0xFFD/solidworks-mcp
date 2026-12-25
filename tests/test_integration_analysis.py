"""Frames, sections and bolt patterns read from a real SolidWorks model, against numbers worked out by hand."""

from __future__ import annotations

from math import pi
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()


async def _lines(c: Session, on: str, *lines: tuple[list[float], list[float]]) -> None:
    await c.call("start_sketch", on=on)
    await c.call("sketch", entities=[{"type": "line", "from": a, "to": b} for a, b in lines])
    await c.call("finish_sketch")


def test_frame_check_reads_the_weldment(tmp_path: Path):
    """A portal of 60x40x3 tube, 800 wide and 500 high with fixed feet and 1000 N at a corner, by slope and deflection: feet 152 983 and 150 120 N mm, 246.12 N up and down, sway 0.4435 mm. Then a skew angle,
    mirrored, turned and moved off its line, that hangs from one end by its own weight: what holds it must be its weight at the
    centre of mass that SolidWorks finds."""
    async def body(c: Session):
        await c.call("new_document", kind="part")
        await _lines(c, "plane:Front", ([0, 0], [0, 500]), ([0, 500], [800, 500]), ([800, 500], [800, 0]))
        names = [n for row in (await c.call("structural_member", shape="rect_tube", size=[60, 40, 3]))["profile_axes"] for n in row["members"]]
        feet = [{"at": [0, 0, 0], "fix": "fixed"}, {"at": [800, 0, 0], "fix": "fixed"}]
        material = {"e_modulus": 71000, "yield_strength": 276}
        r = await c.call("frame_check", supports=feet, loads=[{"at": [0, 500, 0], "force": [1000, 0, 0]}], details=[names[0]], **material)
        assert r["members_read"] == 3 and {m["section"] for m in r["members"]} == {"rect_tube 60x40x3"} and {m["member"] for m in r["members"]} == set(names)
        left, right = r["reactions"]
        assert [left["moment_Nmm"][2], right["moment_Nmm"][2]] == pytest.approx([152983, 150120], rel=1e-3)
        assert [left["force_N"][1], right["force_N"][1]] == pytest.approx([-246.12, 246.12], rel=1e-3)
        assert r["max_deflection_mm"] == pytest.approx(0.4435, rel=2e-3)
        # 152 983 N mm on 273 852 mm4 and 246 N on 564 mm2, with the peak shear stress of 504 N
        direct, shear = 152983 * 30 / 273852 + 246.12 / 564, 504 * (40 * 3 * 57 / 2 + 3 * 27 ** 2) / (273852 * 6)
        assert max(m["max_stress_MPa"] for m in r["members"]) == pytest.approx((direct ** 2 + 3 * shear ** 2) ** 0.5, rel=2e-3)
        # caps on the feet are no members, and a hole in the beam is not in the sections: both are said
        await c.call("end_cap", thickness=4)
        await c.call("start_sketch", on="plane:Front")
        await c.call("sketch", entities=[{"type": "circle", "center": [400, 500], "diameter": 10}])
        await c.call("finish_sketch")
        await c.call("extrude", depth=0, cut=True, end="through_all_both")
        r = await c.call("frame_check", supports=feet, inertia_g=[0, -1, 0], density=2700, **material)
        assert sum(f["force_N"][1] for f in r["reactions"]) == pytest.approx(564 * 1800 * 2.7e-6 * 9.80665, rel=1e-3)
        assert [b["kg"] for b in r["not_in_the_frame"]] == pytest.approx([60 * 40 * 4 * 2.7e-6] * 2, rel=1e-3)
        assert "cuts, holes" in r["warnings"][0] and len(r["warnings"][0].split(":")[0].split(", ")) == 1 and "masses" in r["warnings"][1]

        await c.call("new_document", kind="part")
        await _lines(c, "3d", ([0, 0, 0], [200, 100, 400]))
        await c.call("structural_member", shape="angle", size=[50, 30, 4], mirror="horizontal", angle=25, locate=[10, 5])
        mass = await c.call("mass_properties")
        r = await c.call("frame_check", supports=[{"at": [0, 0, 0], "fix": "fixed"}], inertia_g=[0, -1, 0], density=2700, **material)
        weight = mass["volume_mm3"] * 2.7e-6 * 9.80665
        x, _, z = mass["center_of_mass_mm"]
        [held] = r["reactions"]
        assert held["force_N"] == pytest.approx([0, weight, 0], rel=1e-3, abs=1e-3)
        assert held["moment_Nmm"] == pytest.approx([-z * weight, 0, x * weight], rel=1e-3, abs=0.5)
        await c.call("new_document", kind="part")
        assert "structural_member" in await c.fails("frame_check", supports=feet, inertia_g=[0, -1, 0], **material)

    run(tmp_path, body)


def test_a_member_trimmed_to_another_is_whole(tmp_path: Path):
    """The end of a post that stands on a 30 mm beam is moved out of it by 15 mm: that is no cut. A hole drilled through the post is."""
    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await _lines(c, "plane:Front", ([0, 0], [300, 0]))
            await c.call("structural_member", shape="square_tube", size=[30, 3])
            beam = (await c.call("list_bodies"))["bodies"][0]["name"]
            await _lines(c, "plane:Front", ([150, 200], [150, 0]))
            await c.call("structural_member", shape="rect_tube", size=[60, 40, 3])
            post = next(b["name"] for b in (await c.call("list_bodies"))["bodies"] if b["name"] != beam)
            assert [m["moved_mm"] for m in (await c.call("trim_members", members=[post], to=[beam], corner="end"))["members"]] == pytest.approx([-15])
            case = {"supports": [{"at": [x, 0, 0], "fix": "fixed"} for x in (0, 300)], "loads": [{"at": [150, 200, 0], "force": [100, 0, 0]}], "e_modulus": 71000, "yield_strength": 276}
            r = await c.call("frame_check", **case)
            assert r["members_read"] == 2 and not [w for w in r.get("warnings", []) if "cuts, holes" in w], r
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "circle", "center": [150, 100], "diameter": 10}])
            await c.call("finish_sketch")
            await c.call("extrude", depth=0, cut=True, end="through_all_both")
            assert [w.count(",") for w in (await c.call("frame_check", **case))["warnings"] if "cuts, holes" in w] == [2]  # those of the sentence: one member
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_sections_and_holes_from_the_model(tmp_path: Path):
    """member_check with the end face of an angle gives what its shape and size give; a 14x1 tube has 40.84 mm2 and 867.9 mm4; a
    slanted end is refused. A bolt pattern read from four holes gives the hand-calculated 912.0 and 504.8 N."""
    async def body(c: Session):
        await c.call("new_document", kind="part")
        await _lines(c, "3d", ([0, 0, 0], [0, 0, 300]))
        await c.call("structural_member", shape="angle", size=[50, 30, 4])
        case = {"length": 300, "load": 200, "e_modulus": 71000, "yield_strength": 276, "ultimate_strength": 310, "support": "cantilever"}
        by_size = await c.call("member_check", shape="angle", size=[50, 30, 4], direction="y", **case)
        by_face = await c.call("member_check", section="face@25,2,300", direction=[0, 1, 0], **case)
        for key in ("area_mm2", "imax_mm4", "imin_mm4", "r_min_mm"):
            assert by_face["section"][key] == pytest.approx(by_size["section"][key], rel=1e-3)
        for key in ("bending_moment_Nmm", "bending_stress_MPa", "max_stress_MPa", "average_shear_stress_MPa", "deflection_mm", "ms_yield", "ms_ultimate"):
            assert by_face[key] == pytest.approx(by_size[key], rel=1e-3)
        assert by_face["max_shear_stress_MPa"] is None and by_face["not_checked"]
        await _lines(c, "3d", ([300, 0, 0], [300, 0, 300]))
        await c.call("structural_member", shape="round_tube", size=[14, 1])
        tube = await c.call("member_check", section="face@306.5,0,300", direction=[1, 0, 0], **case)
        assert tube["section"]["area_mm2"] == pytest.approx(40.84, abs=0.01) and tube["section"]["imax_mm4"] == pytest.approx(867.9, abs=0.2)
        assert tube["max_stress_MPa"] == pytest.approx(200 * 300 * 7 / (pi / 64 * (14 ** 4 - 12 ** 4)), rel=2e-3)

        await c.call("new_document", kind="part")
        await c.call("start_sketch", on="plane:Front")
        await c.call("sketch", entities=[{"type": "polyline", "closed": True, "points": [[-60, -40], [100, -40], [60, 0], [60, 40], [-60, 40]]}]
                     + [{"type": "circle", "center": [x, y], "diameter": 5.1} for x in (-30, 30) for y in (-20, 20)])
        await c.call("finish_sketch")
        await c.call("extrude", depth=6)
        assert "square" in await c.fails("member_check", section="face@80,-20,3", direction=[0, 0, 1], **case)
        holes = [f"face@{x + 2.55},{y},3" for x in (-30, 30) for y in (-20, 20)]
        r = await c.call("joint_check", kind="bolt_group", holes=holes, force=[0, -1000, 0], at=[100, 0, 3], bolt_shear=5000, thickness=6, bearing_strength=400, diameter=5)
        assert sorted(b["shear_N"] for b in r["bolts"]) == pytest.approx([504.8, 504.8, 912.0, 912.0], abs=0.1)
        assert r["hole_diameters_mm"] == [5.1] * 4 and r["max_tension_N"] == 0 and r["ms"]["shear"] == pytest.approx(5000 / (1.725 * 911.99) - 1, abs=1e-3)
        assert r["bearing_stress_MPa"] == pytest.approx(911.99 / (5 * 6), abs=0.01) and r["bearing_diameter_mm"] == 5 and len(r["warnings"]) == 1

    run(tmp_path, body)
