"""Sheet metal and coped tubes against a real SolidWorks: unfolding for a cut, cuts square to the sheet, drawn flange
profiles, lofted bends, flanges along arcs, corner reliefs, gussets, cross breaks. Every number is worked out by hand from the sheet's size."""

from __future__ import annotations

from math import cos, hypot, pi, radians, sin, sqrt, tan
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()


def _line(a: list[float], b: list[float]) -> dict:
    return {"type": "line", "from": a, "to": b}


def _rect(a: list[float], b: list[float]) -> dict:
    return {"type": "rectangle", "corner1": a, "corner2": b}


async def _sketch(c: Session, on: str, *entities: dict, **how) -> None:
    await c.call("start_sketch", on=on)
    await c.call("sketch", entities=list(entities), **how)
    await c.call("finish_sketch")


async def _plate(c: Session, *entities: dict, thickness: float = 1.5, bend_radius: float = 2.0) -> None:
    """A flat sheet about the origin, 100 x 60 unless drawn otherwise."""
    await c.call("new_document", kind="part")
    await _sketch(c, "plane:Top", *(entities or [_rect([-50, -30], [50, 30])]))
    await c.call("sheet_metal_base", thickness=thickness, bend_radius=bend_radius, k_factor=0.5)


async def _volume(c: Session) -> float:
    return (await c.call("mass_properties"))["volume_mm3"]


async def _names(c: Session) -> list[str]:
    return [f["name"] for f in (await c.call("list_features"))["features"]]


async def _bodies(c: Session) -> dict[str, float]:
    return {b["name"]: b["volume_mm3"] for b in (await c.call("list_bodies"))["bodies"]}


def _circles(path: Path) -> list[float]:
    """Radii of the circles in a DXF file."""
    lines = [x.strip() for x in path.read_text(errors="replace").splitlines()]
    codes = list(zip(lines[0::2], lines[1::2]))
    codes = codes[codes.index(("2", "ENTITIES")):]
    return [float(next(v for k, v in codes[i:] if k == "40")) for i, c in enumerate(codes) if c == ("0", "CIRCLE")]


def test_what_is_left_flat_is_not_released(tmp_path: Path):
    """A bracket that was flattened to look at its blank: saving and exporting say so, of an assembly with it as well, and neither is released.
    The flat view on its drawing is no reason to refuse, and its configuration no dash number."""

    async def body(c: Session):
        what = dict(revision="A", description="FIRST", approved_by="QA", exports=["step"], step_ap="214")
        await _plate(c)
        await c.call("edge_flange", edges=["edge@50,0,0"], length=25)
        await c.call("save_document", path="bracket.sldprt")
        size = next(iter((await c.call("dimensions"))["dimensions"].values()))[0]["name"]  # ends in the name of the file
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="bracket.sldprt", fix=True)
            assert "warning" not in await c.call("save_document", path="top.sldasm") and (await c.call("release", dry_run=True, **what))["ready"]
            await c.call("activate_document", name="bracket.sldprt")
            made = await c.call("flat_pattern", action="flatten")
            assert made["state"] == "flat" and "warning" not in made
            assert "shown flat (Flat-Pattern1)" in (await c.call("save_document"))["warning"] and "shown flat" in (await c.call("export", path="flat.step", step_ap="214"))["warning"]
            assert "warning" not in await c.call("export", path="flat.png")
            assert "shown flat" in (await c.call("release", dry_run=True, **what))["problems"][0] and "shown flat" in await c.fails("release", **what)
            await c.call("activate_document", name="top.sldasm")
            await c.call("rebuild")
            assert "bracket.SLDPRT (shown flat: Flat-Pattern1)" in (await c.call("export", path="top.step", step_ap="214"))["warning"]
            assert "not in its finished shape" in await c.fails("release", **what)
            assert not (tmp_path / "releases" / "bracket").exists() and not (tmp_path / "releases" / "top").exists()
            await c.call("activate_document", name="bracket.sldprt")
            await c.call("flat_pattern", action="fold")
            assert "warning" not in await c.call("save_document")
            await c.call("create_drawing", sheet="A3", isometric=False, annotations=False, save_as="bracket.slddrw")
            await c.call("add_view", orientation="flat_pattern")
            table = await c.call("drawing_table", kind="general", dimensions={size: "L"})
            assert [row[0] for row in table["cells"]] == ["CONFIG", "Default"], table
            await c.call("save_document")
            await c.call("activate_document", name="bracket.sldprt")
            names = [r["config"] for r in (await c.call("configuration_table", columns=[size], export_csv="bracket.csv"))["configurations"]]
            assert len(names) == 2 and [line.split(",")[0] for line in (tmp_path / "bracket.csv").read_text("utf-8-sig").splitlines()] == ["config", "Default"], names
            assert (await c.call("release", drawing="bracket.slddrw", **what))["configuration"] == "Default"
        finally:
            for name in ("bracket.slddrw", "top.sldasm", "bracket.sldprt"):
                if name in str((await c.call("sw_info"))["documents"]).lower():
                    await c.call("close_document", name=name)

    run(tmp_path, body)


def test_cut_across_a_bend_in_the_unfolded_sheet(tmp_path: Path):
    """A round hole on a bend: round in the blank and full size, while the unfolded part is neither saved unnoticed nor released."""

    async def body(c: Session):
        await _plate(c)
        try:
            await c.call("edge_flange", edges=["edge@50,0,0"], length=25)
            solid, box, tree = await _volume(c), await c.call("bounding_box"), await _names(c)
            assert "No bend named" in await c.fails("flat_pattern", action="unfold", bends=["Bend9"])
            assert "not a flat face" in await c.fails("flat_pattern", action="unfold", fixed="edge@-50,0,0")
            assert await _names(c) == tree
            # 25 above the sheet and the sheet itself, less the bend's outside setback of 3.5, and half a turn of its middle line
            half = pi / 2 * (2 + 0.5 * 1.5)
            far = 50 - 3.5 + half + 26.5 - 3.5
            made = await c.call("flat_pattern", action="unfold")
            assert made["unfolded"] == ["EdgeBend1"] and made["state"] == "unfolded"
            assert made["box_mm"][1][0] == pytest.approx(far, abs=0.01) and made["box_mm"][1][1] - made["box_mm"][0][1] == pytest.approx(1.5, abs=1e-3)
            assert "unfolded already" in await c.fails("flat_pattern", action="unfold", bends=["EdgeBend1"])
            middle, flat = 50 - 3.5 + half / 2, await _volume(c)
            y = float(made["fixed"].split(",")[1])
            await _sketch(c, made["fixed"], {"type": "circle", "center": [middle, y, 0], "radius": 5}, coords="model")
            await c.call("extrude", cut=True, end="through_all")
            assert flat - await _volume(c) == pytest.approx(pi * 25 * 1.5, abs=0.01)

            info = await c.call("flat_pattern")
            assert info["state"] == "unfolded" and info["unfolded"] == ["EdgeBend1"] and "action='fold'" in info["warning"]
            assert "still unfolded" in (await c.call("save_document", path="hole.sldprt"))["warning"]
            assert "still unfolded" in (await c.call("export", path="hole.step"))["warning"]
            assert "still unfolded" in str(await c.call("release", revision="A", description="FIRST", approved_by="XX", exports=["step"], dry_run=True))

            back = await c.call("flat_pattern", action="fold", export="hole.dxf")
            assert back["folded"] == ["EdgeBend1"] and back["state"] == "formed" and "warning" not in back
            assert back["flat_size_mm"] == pytest.approx([far + 50, 60], abs=0.01)
            assert _circles(tmp_path / "hole.dxf") == pytest.approx([5.0], abs=1e-4)
            now = await c.call("bounding_box")
            assert now["min"] == pytest.approx(box["min"], abs=1e-3) and now["max"] == pytest.approx(box["max"], abs=1e-3)
            assert solid - await _volume(c) == pytest.approx(pi * 25 * 1.5, abs=0.5)
            assert "warning" not in await c.call("save_document")
            assert "nothing" not in str(await c.call("flat_pattern", action="fold"))  # as before: the part is formed already
        finally:
            await c.call("close_document")

        await _plate(c)  # a tray: four bends open and close in one call, one alone, and the rest after it
        try:
            await c.call("edge_flange", edges=["edge@0,0,30", "edge@0,0,-30"], length=15)
            await c.call("edge_flange", edges=["edge@50,0,0", "edge@-50,0,0"], length=15)
            box = await c.call("bounding_box")
            made = await c.call("flat_pattern", action="unfold")
            assert len(made["unfolded"]) == 4 and made["box_mm"][1][1] - made["box_mm"][0][1] == pytest.approx(1.5, abs=1e-3)
            assert len((await c.call("flat_pattern", action="fold"))["folded"]) == 4
            await c.call("flat_pattern", action="unfold", bends=made["unfolded"][:1])
            assert len((await c.call("flat_pattern", action="unfold"))["unfolded"]) == 3
            back = await c.call("flat_pattern", action="fold")
            assert sorted(back["folded"]) == sorted(made["unfolded"]) and len(back["features"]) == 2
            now = await c.call("bounding_box")
            assert now["min"] == pytest.approx(box["min"], abs=1e-3) and now["max"] == pytest.approx(box["max"], abs=1e-3)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_cuts_square_to_an_inclined_flange(tmp_path: Path):
    """An 8 mm circle drawn on the ground plane, cut through walls that lean. Square to the sheet, the hole is what the slanted
    tool sweeps out of it: the outline as it falls on the wall, lengthened by thickness x tan(lean)."""

    async def body(c: Session):
        await _plate(c)
        try:
            await c.call("edge_flange", edges=["edge@50,0,0"], length=40, angle=45)
            await c.call("edge_flange", edges=["edge@-50,0,0"], length=40, angle=30)

            async def lost(x: float, **how) -> tuple[float, dict]:
                was = await _volume(c)
                await _sketch(c, "plane:Top", {"type": "circle", "center": [x, 0], "radius": 4})
                made = await c.call("extrude", cut=True, end="through_all_both", **how)
                gone = was - await _volume(c)
                await c.call("feature_action", action="delete", features=[made["feature"]])
                assert await _volume(c) == pytest.approx(was, abs=1e-3)
                return gone, made

            for x, lean in ((65, 45), (-65, 30), (0, 0)):
                a = radians(lean)
                gone, made = await lost(x, normal_to_sheet=True)
                assert gone == pytest.approx((pi * 16 / cos(a) + 8 * 1.5 * tan(a)) * 1.5, abs=0.05) and made["square_walls"] >= 1
                gone, made = await lost(x)  # as before without it: a slanted hole
                # with its slanted rim SolidWorks' ordinary accuracy is up to 0.24 mm3 off; at its highest it gives the hand value (measured)
                assert gone == pytest.approx(pi * 16 * 1.5 / cos(a), abs=0.3) and "square_walls" not in made

            # a block beside the sheet stays whole, and nothing is left of the cut that would have met it
            await _sketch(c, "plane:Top", _rect([-10, 40], [10, 60]))
            block = (await c.call("extrude", depth=10, merge=False))["feature"]
            await _sketch(c, "plane:Top", _rect([-4, 20], [4, 50]))
            was, tree = await _volume(c), await _names(c)
            assert f"also meets {block}" in await c.fails("extrude", cut=True, end="through_all_both", normal_to_sheet=True)
            assert await _names(c) == tree and await _volume(c) == pytest.approx(was)
        finally:
            await c.call("close_document")

        await c.call("new_document", kind="part")
        try:
            await _sketch(c, "plane:Top", _rect([-20, -20], [20, 20]))
            await c.call("extrude", depth=5)
            await _sketch(c, "plane:Top", {"type": "circle", "center": [0, 0], "radius": 4})
            assert "needs a sheet metal part" in await c.fails("extrude", cut=True, end="through_all_both", normal_to_sheet=True)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_miter_flange_with_a_drawn_profile(tmp_path: Path):
    """A rim of three lines on two sides of a plate: each side keeps 46.5 (26.5) of the plate's half, 14.5 + 5 + 6.5 mm of the
    lines between their bends, and three bends of a quarter turn at the middle of the sheet."""

    async def body(c: Session):
        await _plate(c)
        try:
            tree, solid, box = await _names(c), await _volume(c), await c.call("bounding_box")
            two = ["edge@0,0,30", "edge@50,0,0"]
            assert "no room for the bends" in await c.fails("miter_flange", edges=two, profile=[[0, 0], [0, 20], [-6, 20], [-6, 10]])
            assert await _names(c) == tree
            made = await c.call("miter_flange", edges=two, profile=[[0, 0], [0, 20], [-12, 20], [-12, 10]])
            side = 3 * pi / 2 * 2.75 + 14.5 + 5 + 6.5
            assert made["flat_size_mm"] == pytest.approx([50 + 46.5 + side, 30 + 26.5 + side], abs=0.01) and made["bends"] == 6 and "warning" not in made
            now = await c.call("bounding_box")
            assert now["max"][1] == pytest.approx(box["max"][1] + 20, abs=1e-3) and now["max"][0] == pytest.approx(50, abs=1e-3)
            await c.call("close_document")
            await _plate(c)
            tall = await c.call("miter_flange", edges=two, length=20)
            await c.call("close_document")
            await _plate(c)
            drawn = await c.call("miter_flange", edges=two, profile=[[0, 0], [0, 20]])
            assert drawn["volume_mm3"] == pytest.approx(tall["volume_mm3"], abs=1e-3) and tall["volume_mm3"] > solid

            await c.call("close_document")  # leaning lines, and one bend towards the part after one away from it
            await _plate(c)
            box = await c.call("bounding_box")
            made = await c.call("miter_flange", edges=["edge@0,0,30"], profile=[[0, 0], [8, 15], [8, 25], [20, 25]])
            assert made["bends"] == 3 and max(made["flat_size_mm"]) == pytest.approx(100, abs=0.01) and "warning" not in made
            # the last line turns away from the part, so the sheet lies on top of it
            assert (await c.call("bounding_box"))["max"][1] == pytest.approx(box["max"][1] + 25 + 1.5, abs=0.01)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_lofted_bends_flatten(tmp_path: Path):
    """A rolled cone, whose blank is a piece of a ring with a known shape, and a round-to-square transition bent on a press brake."""

    async def profiles(c: Session, height: float, *outlines: dict) -> list[str]:
        await c.call("new_document", kind="part")
        await _sketch(c, "plane:Top", outlines[0])
        plane = await c.call("ref_plane", mode="offset", refs=["plane:Top"], distance=height)
        await _sketch(c, f"plane:{plane['feature']}", outlines[1])
        return [s["name"] for s in (await c.call("list_features"))["features"] if s["type"] == "ProfileFeature"]

    def ring(r: float) -> dict:  # open by 1 mm
        y = -sqrt(r * r - 0.25)
        return {"type": "arc", "center": [0, 0], "start": [0.5, y], "end": [-0.5, y], "direction": "ccw"}

    async def body(c: Session):
        two = await profiles(c, 80, ring(50), ring(30))
        try:
            tree = await _names(c)
            made = await c.call("lofted_bend", profiles=two, thickness=1.5)
            slant = hypot(80, 20)
            r1, r2 = (r + 0.75 * 80 / slant for r in (50, 30))  # of the middle of the sheet, which lies on the outside of the profiles
            assert made["volume_mm3"] == pytest.approx((pi * (r1 + r2) - 1) * slant * 1.5, rel=0.01) and made["bends"] == 0 and "warning" not in made
            # unrolled: a ring of r x slant / 20, over 360 degrees x 20 / slant (87.3) less the gap
            out, inner = r1 * slant / 20, r2 * slant / 20
            turn = (2 * pi - 0.02) * 20 / slant
            assert made["flat_size_mm"] == pytest.approx([out * sin(turn), out - inner * cos(turn)], rel=0.02)
            assert await _names(c) != tree and (await c.call("flat_pattern"))["state"] == "formed"
        finally:
            await c.call("close_document")

        square = [[0.5, -40], [40, -40], [40, 40], [-40, 40], [-40, -40], [-0.5, -40]]
        two = await profiles(c, 70, ring(30), {"type": "polyline", "points": square, "radius": 10})
        try:
            made = await c.call("lofted_bend", profiles=two, thickness=1.5, method="bent", bend_radius=2)
            assert made["bends"] == 4 * 3 and made["volume_mm3"] == pytest.approx(26508.4, rel=2e-3) and made["flat_size_mm"] == pytest.approx([269.77, 106.21], abs=0.2)
            schedule = (await c.call("flat_pattern", bend_schedule=True))["bend_schedule"]
            assert len(schedule) == 12 and all(b.get("radius", 2) == pytest.approx(2) for b in schedule)
        finally:
            await c.call("close_document")

        for first, says in (({"type": "circle", "center": [0, 0], "radius": 30}, "gap of about 1 mm"), ({"type": "polyline", "points": square}, "sharp corner")):
            two = await profiles(c, 70, first, ring(20))
            try:
                tree = await _names(c)
                assert says in await c.fails("lofted_bend", profiles=two, thickness=1.5)
                assert await _names(c) == tree
            finally:
                await c.call("close_document")

    run(tmp_path, body)


def test_flange_along_a_rounded_end(tmp_path: Path):
    """A plate 100 wide whose far end is a half circle of radius 50: one 12 mm flange along both sides and round the end."""

    async def body(c: Session):
        outline = [_line([-50, 0], [-50, 40]), {"type": "arc", "center": [0, 40], "start": [50, 40], "end": [-50, 40], "direction": "ccw"}, _line([50, 40], [50, 0]), _line([50, 0], [-50, 0])]
        await _plate(c, *outline)
        try:
            tree, solid, box = await _names(c), await _volume(c), await c.call("bounding_box")
            chain = ["edge@0,0,-90", "edge@50,0,-20", "edge@-50,0,-20"]
            assert "one chain that is open" in await c.fails("edge_flange", edges=["edge@0,0,-90", "edge@0,0,0"], length=12)
            assert "straight edges" in await c.fails("edge_flange", edges=chain, length=12, width=20)
            assert await _names(c) == tree
            made = await c.call("edge_flange", edges=chain, length=12)
            assert made["method"] == "swept_flange" and made["type"] == "SweptFlange" and "warning" not in made
            # the wall's section, 10 high above the bend, a quarter ring of 2 to 3.5, less the 3.5 of flat sheet that the bend takes the
            # place of, along two sides of 40 and round half a turn at the distance of each one's centroid (Pappus)
            ring, middle = pi / 4 * (3.5**2 - 2**2), 4 / (3 * pi) * (3.5**3 - 2**3) / (3.5**2 - 2**2)
            parts = [(10 * 1.5, 50 - 0.75), (ring, 46.5 + middle), (-3.5 * 1.5, 50 - 1.75)]
            assert made["volume_mm3"] - solid == pytest.approx(sum(area * (80 + pi * r) for area, r in parts), abs=0.1)
            wide = pi / 2 * 2.75 + 10 - 3.5  # what the flange adds to the sheet on each side
            assert made["flat_size_mm"] == pytest.approx([100 + 2 * wide, 90 + wide], abs=0.01)
            now = await c.call("bounding_box")
            assert now["max"][1] == pytest.approx(box["max"][1] + 12, abs=1e-3) and now["size"][0] == pytest.approx(100, abs=1e-3)
        finally:
            await c.call("close_document")

        # leaning flanges are as high as their length says; the rim of a hole is refused, and straight edges get the flange they always got
        await _plate(c, *outline)
        try:
            box = await c.call("bounding_box")
            made = await c.call("edge_flange", edges=chain, length=12, angle=80, bend_radius=3)
            assert (await c.call("bounding_box"))["max"][1] == pytest.approx(box["max"][1] + 12 * sin(radians(80)), abs=0.01) and "warning" not in made
        finally:
            await c.call("close_document")
        await _plate(c, _rect([-50, -30], [50, 30]), {"type": "circle", "center": [0, 0], "radius": 15})
        try:
            assert "runs all the way round" in await c.fails("edge_flange", edges=["edge@15,0,0"], length=6)
            assert (await c.call("edge_flange", edges=["edge@50,0,0"], length=12))["type"] == "EdgeFlange"
        finally:
            await c.call("close_document")

    run(tmp_path, body)


async def _tray(c: Session) -> list[float]:
    """The plate with a flange of 20 on each side; returns its blank size."""
    await _plate(c)
    await c.call("edge_flange", edges=["edge@0,0,30", "edge@0,0,-30"], length=20)
    await c.call("edge_flange", edges=["edge@50,0,0", "edge@-50,0,0"], length=20)
    return (await c.call("flat_pattern"))["flat_size_mm"]


def test_broken_corners_of_a_tray(tmp_path: Path):
    async def body(c: Session):
        blank = await _tray(c)
        try:
            tree = await _names(c)
            made = await c.call("closed_corner", faces=["face@0,10,30"], break_radius=3)
            assert made["corners"] == 2 and made["removed_mm3"] == pytest.approx(2 * (1 - pi / 4) * 9 * 1.5, abs=0.01) and made["flat_size_mm"] == pytest.approx(blank, abs=0.01)
            made = await c.call("closed_corner", faces=["face@0,10,-30"], break_chamfer=3)
            assert made["corners"] == 2 and made["removed_mm3"] == pytest.approx(2 * 4.5 * 1.5, abs=0.01)
            now = await _names(c)
            assert "has room for 40 mm" in await c.fails("closed_corner", faces=["face@50,10,0"], break_chamfer=40)
            assert await _names(c) == now and len(now) == len(tree) + 2
            made = await c.call("closed_corner", break_radius=2)  # what is left: the other two walls, whose tops are as long
            assert made["corners"] >= 4 and made["removed_mm3"] >= 4 * (1 - pi / 4) * 4 * 1.5 - 0.01 and made["bends"] == 4
            assert "no sharp outside corners" in await c.fails("closed_corner", faces=["face@50,10,0"], break_radius=2)
        finally:
            await c.call("close_document")
        await _plate(c)  # bent outside the plate: its own corners lie between two bends, with sheet round three quarters of them
        try:
            await c.call("edge_flange", edges=["edge@0,0,30", "edge@0,0,-30", "edge@50,0,0", "edge@-50,0,0"], length=20, position="bend_outside")
            made = await c.call("closed_corner", break_radius=2)
            assert made["corners"] == 8 and made["removed_mm3"] == pytest.approx(8 * (1 - pi / 4) * 4 * 1.5, abs=0.02)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_round_reliefs_in_the_corners_of_a_tray(tmp_path: Path):
    async def body(c: Session):
        blank = await _tray(c)
        try:
            # the bends are 4.32 mm of sheet wide, so a small hole where they cross does not reach past them: 6 mm is too little, 6.08 enough
            tree, solid = await _names(c), await _volume(c)
            assert "larger diameter" in await c.fails("closed_corner", relief_diameter=4)
            assert await _names(c) == tree and await _volume(c) == pytest.approx(solid)
            made = await c.call("closed_corner", relief_diameter=8)
            assert made["corners"] == 4 and made["bends"] == 4 and "warning" not in made and "rebuild" not in made
            # round the crossing of two bend lines at least the quarter towards the bottom is sheet, and never more than the whole circle
            assert 4 * pi * 16 / 4 * 1.5 * 0.99 < made["removed_mm3"] < 4 * pi * 16 * 1.5
            assert made["flat_size_mm"] == pytest.approx(blank, abs=0.01)
        finally:
            await c.call("close_document")
        await _plate(c)
        try:
            tree = await _names(c)
            assert "no corner" in await c.fails("closed_corner", relief_diameter=6)
            assert await _names(c) == tree
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_square_and_slotted_reliefs_in_the_corners_of_a_tray(tmp_path: Path):
    """The blank is 137.64 x 97.64 less four corners. Of each hole about the crossing of two bend lines, the quarter towards the outside lies
    beyond the edge of those corners, 2.66 from the bend lines to one side and with 6.16 of the hole inside it."""

    async def blank(c: Session) -> float:
        assert (await c.call("flat_pattern", action="flatten"))["state"] == "flat"
        try:
            return await _volume(c)
        finally:
            await c.call("flat_pattern", action="fold")

    async def body(c: Session):
        await _tray(c)
        try:
            tree, solid, sheet = await _names(c), await _volume(c), await blank(c)
            assert "larger square" in await c.fails("closed_corner", relief_square=[4]) and "larger slot" in await c.fails("closed_corner", relief_slot=[6, 3])
            assert await _names(c) == tree and await _volume(c) == pytest.approx(solid)
            made = await c.call("closed_corner", relief_square=[8])
            assert made["corners"] == 4 and made["bends"] == 4 and "warning" not in made and "rebuild" not in made
            assert sheet - await blank(c) == pytest.approx(4 * 1.5 * (64 - 2.6598 * 6.1598), abs=0.05)
            assert await _volume(c) == pytest.approx(solid - made["removed_mm3"], abs=0.01)
            await c.call("feature_action", action="delete", features=[made["feature"]])
            assert await _volume(c) == pytest.approx(solid)
            made = await c.call("closed_corner", relief_slot=[10, 6])  # 53.27 mm2 of slot, 36.90 of them on the sheet
            assert made["corners"] == 4 and await _names(c) != tree
            await c.call("undo")  # one step, and the part is not left flat
            assert await _names(c) == tree and (await c.call("flat_pattern"))["state"] == "formed" and await _volume(c) == pytest.approx(solid)
            await c.call("closed_corner", relief_slot=[10, 6])
            assert sheet - await blank(c) == pytest.approx(4 * 1.5 * 36.90, abs=0.1)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def _pressed(a: float, b: float, angle: float, width: float, r: float = 2.0, t: float = 1.5) -> float:
    """Volume that a gusset with a flat back adds to a bend whose walls stand at this angle: the solid across the inside less the
    groove on the outside, whose slope is a thickness behind the one of the gusset and whose sides are a thickness nearer together."""
    phi = radians(angle)
    beside = 1 / tan(phi / 2) - (pi - phi) / 2  # what a bend of radius 1 leaves of its corner
    height = a * b * sin(phi) / sqrt(a * a + b * b - 2 * a * b * cos(phi))
    outer = 1 + t * ((1 / a + 1 / b) / sin(phi) - 1 / height)  # the triangle from the corner of the outsides is so much larger
    return width * (a * b * sin(phi) / 2 - r * r * beside) - (width - 2 * t) * (a * b * outer**2 * sin(phi) / 2 - (r + t) ** 2 * beside)


def test_gussets_pressed_into_a_bend(tmp_path: Path):
    async def body(c: Session):
        await _plate(c)
        try:
            await c.call("edge_flange", edges=["edge@0,0,30"], length=40)
            blank, solid, tree = (await c.call("flat_pattern"))["flat_size_mm"], await _volume(c), await _names(c)
            plain = await c.call("dfm_check", process="sheet_metal", limits={"bend_radius_t": 1.0})
            walls = ["face@0,0,-20", "face@45,30,28.5"]  # their planes meet at y = 0, z = 28.5
            for wrong, said in ((dict(size=[20, 45]), "needs 45 mm of flat wall"), (dict(size=[3.5, 20]), "more than 3.500 mm"), (dict(width=3), "more than 3 mm"),
                                (dict(at=[[46, 0, 0]]), "the bend ends there"), (dict(at=[[-45, 0, 0]]), "flush with an end"), (dict(faces=[walls[0], "face@45,30,30"]), "do not meet at a bend")):
                assert said in await c.fails("sheet_metal_gusset", **dict(faces=walls, size=[20, 15], width=10) | wrong)
            assert await _names(c) == tree and await _volume(c) == pytest.approx(solid)
            made = await c.call("sheet_metal_gusset", faces=walls, size=[20, 15], width=10, back="flat")
            assert made["centers"] == [[0, 0, 28.5]] and "rebuild" not in made and made["flat_size_mm"] == pytest.approx(blank, abs=0.001)
            one = await _volume(c)
            assert one - solid == pytest.approx(_pressed(20, 15, 90, 10), abs=0.01) and _pressed(20, 15, 90, 10) == pytest.approx(352.193, abs=0.001)
            # its back runs from (0, 8.5) to (15, 28.5) in y and z: 20 along the first wall and 15 along the second
            slopes = [f["point"] for f in (await c.call("list_faces"))["faces"] if f["type"] == "plane" and f["normal"] == pytest.approx([0, 0.8, -0.6], abs=1e-4)]
            assert [0.8 * p[1] - 0.6 * p[2] for p in slopes] == pytest.approx([-5.1], abs=0.001)
            # two more with round backs, picked on the outside of the sheet and in the wrong order
            made = await c.call("sheet_metal_gusset", faces=["face@0,-1.5,-20", "face@45,30,30"], size=[15, 15], width=12, at=[[30, 0, 0], [-30, 9, 20]])
            assert made["centers"] == [[-30, 0, 28.5], [30, 0, 28.5]] and len(made["features"]) == 2
            two = await _volume(c)
            assert 0 < two - one < 2 * _pressed(15, 15, 90, 12)
            assert "another gusset is in the way" in await c.fails("sheet_metal_gusset", faces=walls, size=[20, 15], width=10, at=[[20, 0, 0], [40, 0, 0]])
            assert await _volume(c) == pytest.approx(two)
            # between those three and the ends of the bend; they need more than 3.5 mm on each wall
            made = await c.call("sheet_metal_gusset", faces=walls, size=[4, 4], width=4, back="flat", at=[[x, 0, 0] for x in (47.9, 15, -45)])
            assert [p[0] for p in made["centers"]] == [-45, 15, 47.9]
            assert await _volume(c) - two == pytest.approx(3 * _pressed(4, 4, 90, 4), abs=0.01)
            assert (await c.call("flat_pattern"))["flat_size_mm"] == pytest.approx(blank, abs=0.001) and (await c.call("check_geometry"))["ok"]
            # to a check of the sheet they are neither bends nor cut-outs, though they divide the bend and its walls
            out = await c.call("dfm_check", process="sheet_metal", limits={"bend_radius_t": 1.0})
            before, after = ({k: v for k, v in o["sheets"][0].items() if k != "body"} for o in (plain, out))  # the body goes by the last gusset
            assert out["findings"] == plain["findings"] == [] and out["checked"] == plain["checked"] and before == after and after["bends"] == 1
            assert sum("the gussets themselves" in str(gap) for gap in out["not_checked"]) == 1
        finally:
            await c.call("close_document")
        await _plate(c)  # one so wide that the groove takes away more than the rib adds, and one too wide for a round back
        try:
            await c.call("edge_flange", edges=["edge@0,0,30"], length=40)
            solid = await _volume(c)
            assert "back='flat'" in await c.fails("sheet_metal_gusset", faces=walls, size=[20, 15], width=60)
            made = await c.call("sheet_metal_gusset", faces=walls, size=[20, 15], width=60, back="flat")
            assert await _volume(c) - solid == pytest.approx(_pressed(20, 15, 90, 60), abs=0.01) and _pressed(20, 15, 90, 60) < -300
            assert made["flat_size_mm"] == pytest.approx(blank, abs=0.001) and made["bends"] == 1
        finally:
            await c.call("close_document")
        await _plate(c)  # a flange bent by 60 degrees: the walls stand at 120
        try:
            await c.call("edge_flange", edges=["edge@0,0,30"], length=30, angle=60)
            solid = await _volume(c)
            slope = next(f for f in (await c.call("list_faces"))["faces"] if f["type"] == "plane" and f["normal"][1] > 0.4 and f["normal"][2] < -0.8)
            made = await c.call("sheet_metal_gusset", faces=["face@40,0,-20", "face@{},{},{}".format(*slope["point"])], size=[20, 15], width=10, back="flat", at=[[-20, 0, 0]])
            assert await _volume(c) - solid == pytest.approx(_pressed(20, 15, 120, 10), abs=0.01) and made["centers"][0][0] == -20
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_the_sheet_metal_check_sees_past_gussets(tmp_path: Path):
    """Copies of a gusset and the rounds on its edges belong to other features; a hole is as near to a bend under a gusset as elsewhere;
    and a slot that parts a gusset parts the bend."""
    walls, crossed = ["face@0,0,-20", "face@45,30,28.5"], ("hole_to_bend_t", "cut-out that runs right across the bend")

    async def body(c: Session):
        async def bracket(**gusset):
            await _plate(c)
            await c.call("edge_flange", edges=["edge@0,0,30"], length=40)
            await c.call("sheet_metal_gusset", faces=walls, back="flat", **{"size": [20, 15], "width": 10} | gusset)

        async def check() -> tuple[list, dict]:
            out = await c.call("dfm_check", process="sheet_metal", limits={"bend_radius_t": 1.0})
            assert not any("not recognised" in str(gap) for gap in out["not_checked"]), out["not_checked"]
            return [(f["rule"], f["what"]) for f in out["findings"]], out

        async def drill(x: float, z: float, d: float):
            await _sketch(c, "plane:Top", {"type": "circle", "center": [x, 0, z], "radius": d / 2}, coords="model")
            await c.call("extrude", cut=True, end="through_all_both")

        for at, copy in (([20, 0, 0], ("mirror", dict(plane="plane:Right", features=["Sheet Metal Gusset1"]))),
                         ([-30, 0, 0], ("linear_pattern", dict(features=["Sheet Metal Gusset1"], direction="plane:Right", count=3, spacing=25))),
                         ([20, 0, 0], ("mirror", dict(plane="face@50,-0.75,0", bodies=True)))):
            await bracket(at=[at])
            try:
                await c.call(copy[0], **copy[1])
                found, out = await check()
                assert found == [] and out["sheets"][0]["bends"] == 1, (copy, out)
            finally:
                await c.call("close_document")
        await bracket()
        try:
            await c.call("fillet", edges=["edge@5,0,18", "edge@5,0.5858,27.9142", "edge@5,10,28.5"], radius=0.5)
            await drill(10, 17, 4)  # 2.5 mm from the foot of the round, which is no edge of the sheet
            found, out = await check()
            assert found == [] and out["sheets"][0]["bends"] == 1 and out["checked"]["hole_to_bend_t"]["tightest"]["value"] == pytest.approx(7.5)
        finally:
            await c.call("close_document")
        await bracket()
        try:
            await c.call("feature_action", action="delete", features=["Sheet Metal Gusset1"])
            await drill(0, 21.5, 3)  # ends 3.5 mm before the bend, and 2.5 t is 3.75
            for ribs in (0, 1):
                found, out = await check()
                assert [rule for rule, _ in found] == ["hole_to_bend_t"] and out["findings"][0]["value"] == pytest.approx(3.5, abs=0.001) and out["ok"] is False, (ribs, out)
                if not ribs:
                    await c.call("sheet_metal_gusset", faces=["face@40,0,-20", walls[1]], back="flat", size=[4, 4], width=12, at=[[0, 0, 0]])
        finally:
            await c.call("close_document")
        await bracket(width=12)
        try:
            plane = (await c.call("ref_plane", mode="offset", refs=["plane:Right"], distance=2))["feature"]
            await _sketch(c, plane, {"type": "polyline", "points": [[2, -5, 5], [2, -5, 40], [2, 30, 40], [2, 30, 5]], "closed": True}, coords="model")
            await c.call("extrude", depth=4, cut=True, reverse=True)
            found, out = await check()
            assert found == [crossed] and out["sheets"][0]["bends"] == 2
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def _lines(path: Path) -> list[tuple[str, float]]:
    """(line type, length) of the lines in a DXF file."""
    lines = [x.strip() for x in path.read_text(errors="replace").splitlines()]
    codes = list(zip(lines[0::2], lines[1::2]))
    out = []
    for i in range(codes.index(("2", "ENTITIES")), len(codes)):
        if codes[i] == ("0", "LINE"):
            at = dict(codes[i + 1:i + 1 + next(k for k, c in enumerate(codes[i + 1:]) if c[0] == "0")])
            out.append((at["6"], hypot(float(at["11"]) - float(at["10"]), float(at["21"]) - float(at["20"]))))
    return out


def test_cross_breaks_of_a_panel(tmp_path: Path):
    async def body(c: Session):
        await _plate(c)
        try:
            solid, tree = await _volume(c), await _names(c)
            made = await c.call("cross_break", faces=["face@10,0,10"], angle=3)
            (one,) = made["cross_breaks"]
            assert (one["angle"], one["radius"], one["direction"]) == (3, 2, "down")
            assert sorted(sorted(p) for p in one["lines"]) == [[[-50, 0, -30], [50, 0, 30]], [[-50, 0, 30], [50, 0, -30]]]
            assert await _volume(c) == pytest.approx(solid)
            now = await _names(c)
            for wrong in ("face@10,0,10", "face@10,-1.5,10", "face@0,-0.75,30"):  # a second one on either side, and the edge of the sheet
                assert "has no cross break yet" in await c.fails("cross_break", faces=[wrong], angle=3)
            assert await _names(c) == now and len(now) > len(tree)
            await c.call("save_document", path="panel.sldprt")
            info = await c.call("flat_pattern", export="panel.dxf", bend_schedule=True)
            assert info["flat_size_mm"] == pytest.approx([100, 60]) and [b["name"] for b in info["cross_breaks"]] == [one["name"]] and "note" not in info
            drawn = _lines(tmp_path / "panel.dxf")
            creases = [d for kind, d in drawn if not kind.lower().startswith("continuous")]
            assert creases == pytest.approx([hypot(100, 60)] * 2, abs=0.001) and len(drawn) == 6
            # a layout drawn on the panel is not cut out, also while the part is shown flat, and a sheet beside it has no creases
            await _sketch(c, "face@10,0,10", {"type": "rectangle", "corner1": [20, 5], "corner2": [40, 15]})
            rounded = lambda lines: sorted((kind, round(d, 3)) for kind, d in lines)
            for how in ("info", "flatten", "info", "fold"):
                assert (await c.call("flat_pattern", action=how, export="panel.dxf"))["exported"]["replaced"], how
                assert rounded(_lines(tmp_path / "panel.dxf")) == rounded(drawn), how
            assert "Export to .dxf" in await c.fails("flat_pattern", export="panel.dwg") and not (tmp_path / "panel.dwg").exists()
            await _sketch(c, "plane:Top", {"type": "rectangle", "corner1": [80, -30], "corner2": [180, 30]})
            await c.call("sheet_metal_base", thickness=1.5, bend_radius=2, k_factor=0.5)
            two = {b["body"]: b.get("cross_breaks") for b in (await c.call("flat_pattern", bend_schedule=True))["bodies"]}
            assert len(two) == 2 and [b[0]["name"] for b in two.values() if b] == [one["name"]]
        finally:
            await c.call("close_document")
        await _plate(c)
        try:  # up, with a radius of its own; and not over a hole
            made = await c.call("cross_break", faces=["face@10,-1.5,10"], angle=2, radius=0.5, direction="up")
            assert made["cross_breaks"][0] | {"lines": 0, "name": 0} == {"name": 0, "angle": 2, "radius": 0.5, "direction": "up", "lines": 0}
            await c.call("feature_action", action="delete", features=[made["feature"]])
            await _sketch(c, "face@0,0,0", {"type": "circle", "center": [0, 0], "radius": 5})
            await c.call("extrude", cut=True, end="through_all")
            tree = await _names(c)
            assert "a hole, a notch or an inside corner" in await c.fails("cross_break", faces=["face@30,0,10"], angle=2)
            assert await _names(c) == tree
        finally:
            await c.call("close_document")

    run(tmp_path, body)


async def _member(c: Session, shape: str, size: list[float], a: list[float], b: list[float]) -> str:
    """A structural member along a line of its own; returns the name of its body."""
    await _sketch(c, "3d", _line(a, b))
    return (await c.call("structural_member", shape=shape, size=size))["profile_axes"][0]["members"][0]


def test_coped_tubes_and_slanted_braces(tmp_path: Path):
    """What the cut takes off a 30 x 2 tube on a 40 mm one: over its section, how deep each point lies in the big tube."""

    def inside(off: float, lean: float) -> float:
        rings, steps = [13 + 0.25 * (k + 0.5) for k in range(8)], [2 * pi * (i + 0.5) / 400 for i in range(400)]
        return sum(sqrt(400 - (off + r * sin(p)) ** 2) * r for r in rings for p in steps) * 0.25 * 2 * pi / 400 / sin(radians(lean))

    async def body(c: Session):
        tube, material = pi * (15**2 - 13**2), {"e_modulus": 71000, "yield_strength": 276}
        await c.call("new_document", kind="part")
        try:
            main = await _member(c, "round_tube", [40, 2], [-150, 0, 0], [150, 0, 0])
            post = await _member(c, "round_tube", [30, 2], [0, 0, 3], [0, 200, 3])
            frame = {"supports": [{"at": [x, 0, 0], "fix": "fixed"} for x in (-150, 150)], "loads": [{"at": [0, 200, 3], "force": [100, 0, 0]}], "links": [[[0, 0, 0], [0, 0, 3]]]}
            before = {m["member"]: (m["section"], m["max_stress_MPa"]) for m in (await c.call("frame_check", **frame, **material))["members"]}
            listed, tree, solid = (await c.call("cut_list"))["items"], await _names(c), await _volume(c)
            assert "does not end at" in await c.fails("trim_members", members=[main], to=[post], corner="end")  # it runs on past the post
            assert await _names(c) == tree and await _volume(c) == pytest.approx(solid)

            made = await c.call("trim_members", members=[post], to=[main], corner="end", template="cope.csv")
            row = made["members"][0]
            assert row["member"] == post and row["method"] == "surface_cut" and "renamed" not in row and row["angle_deg"] == pytest.approx(90)
            assert row["volume_mm3"] == pytest.approx(200 * tube - inside(3, 90), abs=5)
            assert solid - await _volume(c) == pytest.approx(inside(3, 90), abs=5)  # the main tube is whole
            assert made["template"]["tubes"][0]["circumference_mm"] == pytest.approx(30 * pi, abs=1e-3) and len((tmp_path / "cope.csv").read_text("utf-8-sig").splitlines()) == 74
            # cut from the middle of the tube, 200 long, to its longest point, where the big tube is lowest under it
            now = (await c.call("cut_list"))["items"]
            assert [i.get("description") for i in now] == [i.get("description") for i in listed] and len(now) == 2
            assert 200 - sqrt(400 - 18**2) - 0.01 <= min(i["length_mm"] for i in now) <= 200.01
            await c.call("save_document", path="node.sldprt")
            await c.call("close_document")
            await c.call("open_document", path="node.sldprt")
            await c.call("rebuild")
            assert {b["name"] for b in (await c.call("list_bodies"))["bodies"]} == {main, post}
            after = {m["member"]: (m["section"], m["max_stress_MPa"]) for m in (await c.call("frame_check", **frame, **material))["members"]}
            assert after.keys() == before.keys() and all(after[k][0] == before[k][0] and after[k][1] == pytest.approx(before[k][1]) for k in before)
        finally:
            await c.call("close_document")

        await c.call("new_document", kind="part")  # a wide tube that ends on a narrow one does not fit round it
        try:
            narrow = await _member(c, "round_tube", [30, 2], [-150, 0, 0], [150, 0, 0])
            wide = await _member(c, "round_tube", [40, 2], [0, 0, 0], [0, 200, 0])
            tree, solid = await _names(c), await _volume(c)
            assert "wider than the round member" in await c.fails("trim_members", members=[wide], to=[narrow], corner="end")
            assert await _names(c) == tree and await _volume(c) == pytest.approx(solid)
        finally:
            await c.call("close_document")

        await c.call("new_document", kind="part")  # leaning by 60 degrees, and drawn 30 mm short of the axis
        try:
            main = await _member(c, "round_tube", [40, 2], [-150, 0, 0], [150, 0, 0])
            a, b = ([r * cos(radians(60)), r * sin(radians(60)), 0] for r in (30, 230))
            post = await _member(c, "round_tube", [30, 2], b, a)
            row = (await c.call("trim_members", members=[post], to=[main], corner="end"))["members"][0]
            assert row["angle_deg"] == pytest.approx(60) and row["volume_mm3"] == pytest.approx(230 * tube - inside(0, 60), abs=5)
        finally:
            await c.call("close_document")

        await c.call("new_document", kind="part")  # a diagonal brace: 25 x sqrt(2) shorter along its axis than drawn
        try:
            beam = await _member(c, "square_tube", [50, 3], [-300, 0, 0], [300, 0, 0])
            brace = await _member(c, "square_tube", [40, 3], [0, 0, 0], [200, 200, 0])
            area = await _volume(c) - 600 * (50**2 - 44**2)
            made = await c.call("trim_members", members=[brace], to=[beam], corner="end")
            row = made["members"][0]
            assert row["member"] == brace and row["volume_mm3"] == pytest.approx(area * (1 - 25 / 200), rel=1e-3) and row["angle_deg"] == pytest.approx(45)
            assert (await c.call("check_geometry"))["ok"]
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_a_refused_cope_leaves_every_member_alone(tmp_path: Path):
    """The second brace has a hole where it is cut, so more is missing than its section says: refused, after the first one was coped already."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            main = await _member(c, "round_tube", [40, 2], [-200, 0, 0], [200, 0, 0])
            one, two, three = [await _member(c, "round_tube", [30, 2], [x, 0, 0], [x, 200, 0]) for x in (-60, 60, 140)]
            for x, y, name in ((60, 10, two), (140, 100, three)):
                await _sketch(c, "plane:Front", {"type": "circle", "center": [x, y], "radius": 5})
                await c.call("extrude", cut=True, end="through_all_both", bodies=[f"body:{name}"])
            tree, solids = await _names(c), await _bodies(c)
            two, three = sorted(n for n in solids if n.startswith("Cut-Extrude"))  # SolidWorks lists bodies in any order
            assert "could not cut the end of" in await c.fails("trim_members", members=[one, two], to=[main], corner="end")
            assert await _names(c) == tree and await _bodies(c) == solids
            plain, drilled = (await c.call("trim_members", members=[one, three], to=[main], corner="end"))["members"]
            assert plain["feature_renamed"] == {one: f"{one} drawn"} and "renamed" not in plain and "feature_renamed" not in drilled
            assert (await _bodies(c)).keys() == {main, one, two, drilled["renamed"]}
            assert [n for n in await _names(c) if n in tree] == [n for n in tree if n != one]  # the user's cuts among them
        finally:
            await c.call("close_document")

    run(tmp_path, body)
