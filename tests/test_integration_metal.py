"""Sheet metal and weldments against a real SolidWorks: volumes, lengths, positions and what a refused call leaves."""

from __future__ import annotations

import csv
import zipfile
from math import asin, cos, hypot, pi, radians, sin, sqrt, tan
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()


def _line(a: list[float], b: list[float]) -> dict:
    return {"type": "line", "from": a, "to": b}


def _rect(a: list[float], b: list[float]) -> dict:
    return {"type": "rectangle", "corner1": a, "corner2": b}


async def _sketch(c: Session, on: str, *entities: dict) -> None:
    await c.call("start_sketch", on=on)
    await c.call("sketch", entities=list(entities))
    await c.call("finish_sketch")


async def _part(c: Session, on: str, *entities: dict, **document) -> None:
    await c.call("new_document", kind="part", **document)
    await _sketch(c, on, *entities)


def raw(fn):
    """Call SolidWorks from the test itself, for what no tool does: fn gets the session (com.SW)."""
    from solidworks_mcp.com import SW, on_com

    return on_com(lambda: fn(SW))


async def _names(c: Session) -> list[str]:
    return [f["name"] for f in (await c.call("list_features"))["features"]]


async def _volume(c: Session) -> float:
    return (await c.call("mass_properties"))["volume_mm3"]


def _dxf_entities(path: Path) -> list[str]:
    """Kinds of the entities a cutting program sees: in model space, without the text a student licence adds."""
    lines = [x.strip() for x in path.read_text(errors="replace").splitlines()]
    codes = list(zip(lines[0::2], lines[1::2]))
    found: list[list[str]] = []
    for k, v in codes[codes.index(("2", "ENTITIES")) + 1:]:
        if (k, v) == ("0", "ENDSEC"):
            break
        found += [[v]] if k == "0" else []
        if (k, v) == ("67", "1"):  # on a paper sheet
            found[-1].append(k)
    return [f[0] for f in found if len(f) == 1 and f[0] != "MTEXT"]


def test_flanges_by_edge_number_and_lip_side(tmp_path: Path):
    """edge:N refers to the numbers list_edges gave, though the first flanges renumber the edges; a lip turns away from
    the sheet at the edge, also in the notch of an L."""

    async def body(c: Session):
        await _part(c, "plane:Top", _rect([-80, -50], [80, 50]))
        try:
            await c.call("sheet_metal_base", thickness=1.6, bend_radius=1.6)
            top = [e["i"] for e in (await c.call("list_edges", limit=50))["edges"] if abs(e["mid"][1]) < 1e-6]
            made = await c.call("edge_flange", edges=[f"edge:{i}" for i in top], length=20)
            assert len(top) == made["flanges"] == 4 and "warning" not in made
            assert (await c.call("bounding_box"))["size"] == pytest.approx([160, 21.6, 100], abs=0.01)
            info = await c.call("flat_pattern")
            side = 20 - 1.6 + pi / 2 * (1.6 + 0.5 * 1.6) - 3.2  # straight wall and bend, less the corner the bend takes away
            assert info["bends"] == 4 and info["flat_size_mm"] == pytest.approx([160 + 2 * side, 100 + 2 * side], abs=0.01)
            assert (await c.call("check_geometry"))["ok"] is True
            await c.call("close_document")

            await _part(c, "plane:Top", {"type": "polyline", "closed": True, "points": [[0, 0], [100, 0], [100, 40], [40, 40], [40, 100], [0, 100]]})
            await c.call("sheet_metal_base", thickness=2, bend_radius=2)
            await c.call("miter_flange", edges=["edge@40,0,-70"], length=20, lip=8)
            assert (await c.call("measure", refs=["face@45,22,-70"]))["area_mm2"] > 0  # out over the notch
            assert "away from that point" in await c.fails("measure", refs=["face@34,20,-70"])  # and not in over the sheet
            await c.call("close_document")

            # the ends of the legs of a channel, and the outer edge of its web: each flange is made, on the side of its face
            await _part(c, "plane:Front", {"type": "polyline", "points": [[0, 30], [0, 0], [50, 0], [50, 30]]})
            channel = (await c.call("sheet_metal_base", thickness=2, bend_radius=3, depth=20))["volume_mm3"]
            made = await c.call("edge_flange", edges=["edge@0,30,10", "edge@50,30,10", "edge@25,-2,0"], length=15)
            strip = pi / 2 * (3 + 0.5 * 2) + (15 - 3) - (3 + 2)  # what a flange adds to the sheet's length
            assert made["volume_mm3"] == pytest.approx(channel + (20 + 20 + 50 - 2 * 3) * 2 * strip, abs=0.01)
            assert (await c.call("bounding_box"))["min"] == pytest.approx([-2, -17, 0], abs=1e-3)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_blank_sizes_bodies_and_dxf(tmp_path: Path):
    """The blank's own length and width when it lies askew, one row for each sheet metal body, and forming tools in the DXF."""

    async def body(c: Session):
        await _part(c, "plane:Right", _line([0, 0], [51.961524, 30]))  # 60 mm at 30 degrees
        try:
            await c.call("sheet_metal_base", thickness=2, bend_radius=2, depth=100)
            assert (await c.call("flat_pattern"))["flat_size_mm"] == pytest.approx([100, 60], abs=0.01)
            await c.call("close_document")

            await _part(c, "plane:Top", _rect([-50, -30], [50, 30]))
            await c.call("sheet_metal_base", thickness=1, bend_radius=1)
            await c.call("edge_flange", edges=["edge@0,0,30"], length=15)
            await _sketch(c, "plane:Top", _rect([100, -20], [180, 20]))
            await c.call("sheet_metal_base", thickness=1, bend_radius=1)
            await c.call("save_document", path="two.sldprt")
            both = await c.call("flat_pattern", export="both.dxf")
            sizes = {b["body"]: b["flat_size_mm"] for b in both["bodies"]}
            long = 60 - 2 + pi / 2 * 1.5 + 14
            assert sorted(sizes.values()) == [pytest.approx([80, 40], abs=0.01), pytest.approx([100, long], abs=0.01)]
            assert both["state"] == "formed"
            files = {f["body"]: _dxf_entities(Path(f["file"])) for f in both["exported"]["files"]}
            assert {n: len(v) for n, v in files.items()} == {n: 5 if s[1] > 60 else 4 for n, s in sizes.items()}  # one bend line
            assert "one body at a time" in await c.fails("flat_pattern", action="flatten")
            issued = await c.call("release", revision="A", description="FIRST", approved_by="QA", exports=["flat_dxf"])
            assert {f["file"] for f in issued["files"] if f["file"].endswith(".dxf")} == {f"two_A_FLAT_{n}.dxf" for n in sizes}
            plain = next(n for n, s in sizes.items() if s[0] < 90)
            one = await c.call("flat_pattern", body=f"body:{plain}", export="one.dxf")
            assert one["bends"] == 0 and len(_dxf_entities(tmp_path / "one.dxf")) == 4 and "replaced" not in one["exported"]
            dimple = await c.call("forming_tool", tool_name="dimple", position=[140, 0, 0])
            await c.call("save_document")
            with open(tmp_path / "one.dxf"):  # as in a program that shows it
                assert "could not be replaced" in await c.fails("flat_pattern", body=dimple["feature"], export="one.dxf")
            assert len(_dxf_entities(tmp_path / "one.dxf")) == 4
            again = await c.call("flat_pattern", body=dimple["feature"], export="one.dxf")  # the body takes its last feature's name
            assert again["exported"]["replaced"] is True and len(_dxf_entities(tmp_path / "one.dxf")) > 4
            assert sorted(p.name for p in tmp_path.glob("one*")) == ["one.dxf"]
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_forming_tools_on_any_face(tmp_path: Path):
    """A dimple goes on the face it is given, wherever that lies: a face off the origin, a flange, a tilted sheet; flip forms
    it the other way."""

    async def body(c: Session):
        await _part(c, "plane:Top", _rect([-50, -30], [50, 30]))
        try:
            await c.call("sheet_metal_base", thickness=1, bend_radius=1, reverse_thickness=True)
            assert (await c.call("bounding_box"))["min"][1] == 0 and (await c.call("bounding_box"))["max"][1] == 1
            await c.call("forming_tool", tool_name="dimple", position=[25, 1, 0])  # 5 mm deep, away from the picked face
            await c.call("forming_tool", tool_name="dimple", position=[-25, 1, 0], flip=True)
            box = await c.call("bounding_box")
            assert (box["min"][1], box["max"][1]) == pytest.approx((-5, 6), abs=1e-3)
            await c.call("edge_flange", edges=["edge@50,1,0"], length=50)
            assert "could not be placed" in await c.fails("forming_tool", tool_name="dimple", position=[49, 40, 0])  # over its end
            await c.call("forming_tool", tool_name="dimple", position=[49, 27, 0])
            assert (await c.call("bounding_box"))["max"][0] == pytest.approx(55, abs=1e-3)
            await c.call("close_document")

            await _part(c, "plane:Right", _line([0, 0], [51.961524, 30]))  # 60 mm at 30 degrees
            await c.call("sheet_metal_base", thickness=2, bend_radius=2, depth=100)
            before = await _volume(c)
            await c.call("forming_tool", tool_name="dimple", position=[50, 15 - 3 ** 0.5, -26.980762])  # on the underside
            assert await _volume(c) > before
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_jog_offsets_and_refusals(tmp_path: Path):
    """The jog's step is measured on the sheet beyond it, however short and whatever stands on it; a jog that does not form
    leaves nothing behind."""

    async def body(c: Session):
        at = {"line": [[0, 0, -20], [0, 0, 20]], "fixed": [-30, 0, 0]}
        await _part(c, "plane:Top", _rect([-60, -20], [45, 20]))
        try:
            await c.call("sheet_metal_base", thickness=2, bend_radius=2)
            steep = await c.call("jog", offset=20, angle=80, **at)  # the landing is shorter than the step is high
            assert steep["offset"] == pytest.approx(20, abs=0.01)
            assert (await c.call("bounding_box"))["size"][1] == pytest.approx(22, abs=0.01)
            await c.call("close_document")

            await _part(c, "plane:Top", _rect([-60, -20], [40, 20]))
            await c.call("sheet_metal_base", thickness=1.6, bend_radius=1.6)
            await c.call("edge_flange", edges=["edge@40,0,0"], length=15)
            assert (await c.call("jog", offset=5, angle=45, **at))["offset"] == pytest.approx(5, abs=0.01)  # not the flange's 15 mm edge
            await c.call("close_document")

            await _part(c, "plane:Top", _rect([-60, -20], [5, 20]))
            await c.call("sheet_metal_base", thickness=1.6, bend_radius=1.6)
            before = await _names(c)
            assert "did not form" in await c.fails("jog", offset=5, angle=45, **at)
            assert "4.8" not in await c.fails("jog", offset=1, angle=60, **at)  # (2 x 1.6 + 1.6)(1 - cos 60) = 2.4 mm already
            assert await _names(c) == before and await _volume(c) == pytest.approx(65 * 40 * 1.6)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_convert_checks_the_wall(tmp_path: Path):
    """A 2 mm bracket is converted as 2 mm sheet; another thickness is refused and leaves the solid as it was."""

    async def body(c: Session):
        await _part(c, "plane:Front", {"type": "polyline", "closed": True, "points": [[0, 0], [50, 0], [50, 2], [2, 2], [2, 51], [0, 51]]})
        try:
            await c.call("extrude", depth=30)
            solid = (48 + 51) * 2 * 30
            how = {"fixed_face": "face@25,0,15", "bend_edges": ["edge@0,0,15"], "bend_radius": 2}
            before = await _names(c)
            assert "2 mm thick, not 3" in await c.fails("convert_to_sheet_metal", thickness=3, **how)
            assert await _names(c) == before and await _volume(c) == pytest.approx(solid)
            made = await c.call("convert_to_sheet_metal", thickness=2, **how)
            assert made["bends"] == 1 and made["thickness"] == pytest.approx(2) and "warning" not in made
            assert await _volume(c) == pytest.approx(solid - (4**2 - 2**2) * (1 - pi / 4) * 30, rel=1e-6)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_weldment_in_inches(tmp_path: Path):
    """Lengths stay in mm whatever the document's units; members, caps and other bodies are told apart; a sketch is used once."""

    async def body(c: Session):
        await _part(c, "plane:Front", _line([0, 0], [300, 0]), units="ips")
        try:
            tube = {"shape": "rect_tube", "size": [40, 30, 3]}
            row = (await c.call("structural_member", **tube))["cut_list"][0]
            assert row["length_mm"] == pytest.approx(300, abs=1e-3) and row["quantity"] == 1
            before = await _names(c)
            assert "sketch" in await c.fails("structural_member", **tube)  # the only sketch has its member
            await _sketch(c, "plane:Top", {"type": "circle", "center": [0, 300], "diameter": 200})
            assert "two arcs" in await c.fails("structural_member", shape="round_tube", size=[30, 2])
            assert len(await _names(c)) == len(before) + 1  # the circle
            await _sketch(c, "plane:Front", _rect([100, -115], [200, -15]))
            await c.call("extrude", depth=5, end="midplane", merge=False)
            await c.call("end_cap", thickness=4)
            cut = await c.call("cut_list")
            assert (cut["members"], cut["plates"], cut["total_length_mm"]) == (1, 3, pytest.approx(300, abs=1e-3))
            assert sorted(i.get("description", "") for i in cut["items"]) == ["", "END CAP 4 THK", "RECTANGULAR TUBE 40 X 30 X 3"]
            await c.call("close_document")

            await _part(c, "plane:Top", {"type": "arc", "center": [0, 0], "start": [200, 0], "end": [-200, 0], "direction": "ccw"},
                        {"type": "arc", "center": [0, 0], "start": [-200, 0], "end": [200, 0], "direction": "ccw"})
            ring = await c.call("structural_member", shape="round_tube", size=[30, 2])
            assert ring["volume_mm3"] == pytest.approx(2 * pi * 200 * pi * (15**2 - 13**2), rel=1e-4)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_caps_and_tee_joints(tmp_path: Path):
    """Caps close tube ends, not drilled walls or plates; end trims meet a beam narrower than the post, all or none."""

    async def body(c: Session):
        await _part(c, "plane:Top", _rect([-150, -150], [150, 150]), {"type": "circle", "center": [130, 130], "diameter": 9})
        try:
            await c.call("extrude", depth=5, reverse=True)
            await _sketch(c, "plane:Front", _line([0, 0], [0, 200]))
            await c.call("structural_member", shape="rect_tube", size=[40, 30, 3])
            await _sketch(c, "plane:Front", {"type": "circle", "center": [0, 100], "diameter": 8})
            await c.call("extrude", cut=True, end="through_all_both")
            caps = (await c.call("end_cap", thickness=4, inward=True))["caps"]
            assert [x["volume_mm3"] for x in caps] == pytest.approx([40 * 30 * 4])  # the open top alone
            assert (await c.call("bounding_box"))["max"][1] == pytest.approx(200)
            assert "No open tube ends" in await c.fails("end_cap")
            await c.call("close_document")

            await _part(c, "plane:Front", _line([0, 0], [300, 0]))
            await c.call("structural_member", shape="square_tube", size=[30, 3])
            beam = (await c.call("list_bodies"))["bodies"][0]["name"]
            posts = []
            for x, y in ((50, 40), (150, -60), (400, 40)):  # short of the beam, through it, and beside it
                await _sketch(c, "plane:Front", _line([x, 200], [x, y]))
                await c.call("structural_member", shape="rect_tube", size=[60, 40, 3])
                posts.append(next(b["name"] for b in (await c.call("list_bodies"))["bodies"] if b["name"] not in [beam, *posts]))
            before, volume = await _names(c), await _volume(c)
            assert posts[2] in await c.fails("trim_members", members=posts, to=[beam], corner="end")
            assert await _names(c) == before and await _volume(c) == pytest.approx(volume)
            moved = (await c.call("trim_members", members=posts[:2], to=[beam], corner="end"))["members"]
            assert [m["moved_mm"] for m in moved] == pytest.approx([25, -75])
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_tabs_reliefs_and_bend_schedule(tmp_path: Path):
    """A tab centred on its edge, one between two points, their reliefs by volume, and every bend listed for the press brake."""

    async def body(c: Session):
        t = r = 1.6
        await _part(c, "plane:Top", _rect([-80, -50], [80, 50]))
        try:
            plate = (await c.call("sheet_metal_base", thickness=t, bend_radius=r, k_factor=0.42))["volume_mm3"]
            strip = t * (15 - r) + pi / 4 * ((r + t) ** 2 - r**2) - (r + t) * t  # what 1 mm of a 15 mm flange adds
            tab = await c.call("edge_flange", edges=["edge@0,0,50"], length=15, width=40)
            relief = 2 * t / 2 * (r + t + t / 2) * t  # a cut half the thickness wide and past the bend, on either side
            assert tab["widths_mm"] == [40] and tab["volume_mm3"] == pytest.approx(plate + 40 * strip - relief, abs=0.01)
            made = await c.call("edge_flange", edges=["edge@0,0,-50"], length=15, between=[[50, 0, -50], [-30, 0, -50]], relief="tear")
            assert made["widths_mm"] == [80] and made["volume_mm3"] == pytest.approx(tab["volume_mm3"] + 80 * strip, abs=0.01)
            assert (await c.call("measure", refs=["face@49,8,-50"]))["area_mm2"] == pytest.approx(80 * (15 - r), abs=0.01)
            assert "away from that point" in await c.fails("measure", refs=["face@-32,8,-50"])
            assert "shorter than the flange width" in await c.fails("edge_flange", edges=["edge@80,0,0"], length=15, width=120)
            assert "is not on" in await c.fails("edge_flange", edges=["edge@80,0,0"], length=15, between=[[80, 0, 0], [80, 0, 60]])

            await c.call("edge_flange", edges=["edge@80,0,0"], length=20)
            await c.call("edge_flange", edges=["edge@-80,-1.6,0"], length=20, angle=60, bend_radius=3, k_factor=0.3)  # down
            info = await c.call("flat_pattern", bend_schedule=True)
            bends = {round(b["length"]): b for b in info["bend_schedule"] if b["length"] < 99}
            sides = [b for b in info["bend_schedule"] if b["length"] > 99]
            assert info["bends"] == 4 and len(sides) == 2 and [b["order"] for b in info["bend_schedule"]] == [1, 2, 3, 4]
            assert set(bends) == {40, 80} and sorted(x for x, _, _ in bends[80]["lines"][0]) == pytest.approx([-30, 50], abs=1e-3)
            up = "up" if info["up_is"] == [0, 1, 0] else "down"
            assert {b["direction"] for b in (*bends.values(), sides[0])} == {up} and {up, sides[1]["direction"]} == {"up", "down"}
            allowance = pi / 2 * (r + 0.42 * t)
            assert sides[0]["angle"] == 90 and sides[0]["bend_allowance"] == pytest.approx(allowance, abs=1e-3)
            assert sides[0]["lines"][0][0][0] == pytest.approx(80 - r - t + allowance / 2, abs=1e-3)  # the middle of the bend on the blank
            assert (sides[1]["angle"], sides[1]["radius"], sides[1]["k_factor"]) == pytest.approx((60, 3, 0.3))
            assert info["state"] == "formed" and "bend_schedule" not in await c.call("flat_pattern")
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def _gauge_file(path: Path, rows: list[list]) -> None:
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    cells = "".join("<row>" + "".join(f'<c r="{chr(65 + i)}{n}" t="inlineStr"><is><t>{v}</t></is></c>' for i, v in enumerate(row) if v != "") + "</row>"
                    for n, row in enumerate(rows, 1))
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{ns}"><sheetData>{cells}</sheetData></worksheet>')


def test_bend_deductions_allowances_and_tables(tmp_path: Path):
    """The blank is as long as the shop's numbers make it: a deduction is what the legs to the outer virtual sharp are longer."""

    async def body(c: Session):
        _gauge_file(tmp_path / "shop.xlsx", [["Bend Type:", "Bend Deduction"], ["Unit:", "mm"], ["Gauge No.", "Gauge 14"], ["Thickness:", 2],
                                             ["Angle", "Radius"], ["", 2, 3], [45, 1.7, 1.75], [90, 3.5, 3.9], [120, 5.6, 7.2]])
        await _part(c, "plane:Top", _rect([-50, -30], [50, 30]))
        try:
            base = await c.call("sheet_metal_base", thickness=2, bend_radius=2, bend_deduction=3.5)
            assert base["bend_deduction"] == 3.5 and base["k_factor"] is None
            await c.call("edge_flange", edges=["edge@0,0,30"], length=25)
            info = await c.call("flat_pattern", bend_schedule=True)
            assert info["flat_size_mm"] == pytest.approx([100, 60 + 27 - 3.5], abs=0.01) and info["default_bend_deduction"] == 3.5
            assert info["bend_schedule"][0]["bend_allowance"] == pytest.approx(2 * 4 - 3.5, abs=1e-3)
            other = await c.call("edge_flange", edges=["edge@0,0,-30"], length=25, bend_allowance=5)
            assert other["k_factor"] == pytest.approx((5 / (pi / 2) - 2) / 2, abs=1e-4)
            before = await _volume(c)
            assert "Give one of" in await c.fails("edge_flange", edges=["edge@50,0,0"], length=25, k_factor=0.4, bend_deduction=3)
            assert "cannot belong to a 90 degree bend" in await c.fails("edge_flange", edges=["edge@50,0,0"], length=25, bend_deduction=0.35)
            assert "it goes from 45 to 120" in await c.fails("edge_flange", edges=["edge@50,0,0"], length=25, angle=30, gauge_table="shop.xlsx")
            assert await _volume(c) == before
            looked_up = await c.call("edge_flange", edges=["edge@50,0,0"], length=25, angle=105, gauge_table="shop.xlsx")
            # halfway between 4.5 mm of sheet at 90 degrees and 2 tan(60) 4 - 5.6 = 8.2564 at 120
            assert looked_up["bend_deduction"] == pytest.approx(2 * tan(radians(52.5)) * 4 - (4.5 + 8.2564) / 2, abs=1e-3)  # 4.048
            assert looked_up["gauge"] == "Gauge 14" and "interpolated" in looked_up["note"]
            size = (await c.call("flat_pattern"))["flat_size_mm"]
            # material_inside: the flange's outer face goes through the edge that was picked, so leaning back by 15 degrees its
            # outer virtual sharp, on the other face of the sheet, lies a little outside that edge
            sharp = 50 + 2 * tan(radians(15))
            assert (await c.call("measure", refs=[f"face@{50 - 10 * tan(radians(15))},10,0"]))["area_mm2"] > 1000
            leg = 25 + 2 * tan(radians(105 / 2))  # to the outer virtual sharp, from 25 to the inner one
            assert size == pytest.approx([50 + sharp + leg - 4.0476, 60 + 27 - 3.5 + 27 - (2 * 4 - 5)], abs=0.01)
            await c.call("close_document")

            # an open section: each bend takes the value of its own angle; drawn along its inside
            await _part(c, "plane:Front", {"type": "polyline", "points": [[0, 40], [0, 0], [60, 0], [90, 30]]})
            assert "cannot belong to a 90 degree bend" in await c.fails("sheet_metal_base", thickness=2, bend_radius=2, bend_deduction=0.1, depth=20)
            made = await c.call("sheet_metal_base", gauge="14", gauge_table="shop.xlsx", bend_radius=3, depth=20)
            assert {b["angle"]: b["bend_deduction"] for b in made["bends"]} == {45: 1.75, 90: 3.9}
            outside = 40 + 60 + 30 * 2**0.5 + 2 * 2 * tan(radians(45)) + 2 * 2 * tan(radians(22.5))
            assert max((await c.call("flat_pattern"))["flat_size_mm"]) == pytest.approx(outside - 1.75 - 3.9, abs=0.01)
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_two_sheets_keep_their_own_bends(tmp_path: Path):
    """A second base flange of other sheet has a bend value of its own; flanges take the sheet they are on, in a table too."""

    async def body(c: Session):
        _gauge_file(tmp_path / "shop.xlsx", [["Bend Type:", "Bend Deduction"], ["Units:", "mm"], ["Gauge No.", "Gauge 14"], ["Thickness:", 2],
                                             ["Angle", "Radius"], ["", 2], [90, 3.5], ["Gauge No.", "Gauge 18"], ["Thickness:", 1], ["Angle", "Radius"], ["", 1], [90, 1.75]])

        async def blanks() -> dict:
            return {b["thickness"]: b for b in (await c.call("flat_pattern"))["bodies"]}

        await _part(c, "plane:Top", _rect([-50, -30], [50, 30]))
        try:
            await c.call("sheet_metal_base", thickness=2, bend_radius=2, k_factor=0.42)
            await c.call("edge_flange", edges=["edge@0,0,30"], length=25)
            thick = [100, 60 + 27 - (2 * 4 - pi / 2 * (2 + 0.42 * 2))]  # the legs to the outer virtual sharp, less the deduction
            await _sketch(c, "plane:Top", _rect([100, -20], [180, 20]))
            thin = await c.call("sheet_metal_base", thickness=1, bend_radius=1, bend_deduction=1.75)
            assert thin["bend_deduction"] == 1.75 and thin["k_factor"] is None
            flange = await c.call("edge_flange", edges=["edge@140,0,20"], length=15)
            assert flange["bend_deduction"] == 1.75 and flange["k_factor"] == pytest.approx(2.25 / (pi / 2) - 1, abs=1e-4)
            got = await blanks()
            assert got[2]["flat_size_mm"] == pytest.approx(thick, abs=0.01) and got[2]["default_k_factor"] == 0.42
            assert got[1]["flat_size_mm"] == pytest.approx([80, 40 + 16 - 1.75], abs=0.01) and got[1]["default_bend_deduction"] == 1.75

            looked_up = await c.call("edge_flange", edges=["edge@140,0,-20"], length=15, gauge_table="shop.xlsx")
            assert (looked_up["gauge"], looked_up["bend_deduction"]) == ("Gauge 18", 1.75)
            both = ["edge@-50,0,0", "edge@180,0,0"]
            assert "one call for each body" in await c.fails("edge_flange", edges=both, length=12, gauge_table="shop.xlsx")
            assert "radius 1 in 1 mm sheet" in await c.fails("jog", line=[[140, 0, -20], [140, 0, 20]], fixed=[110, 0, 0], offset=0.5, angle=45)
            await c.call("edge_flange", edges=both, length=12, k_factor=0.4)  # a K-factor fits any sheet
            got = await blanks()
            assert got[2]["flat_size_mm"][0] == pytest.approx(100 + 14 - (8 - pi / 2 * 2.8), abs=0.01) and got[2]["bends"] == 2
            assert got[1]["flat_size_mm"] == pytest.approx([80 + 13 - (4 - pi / 2 * 1.4), 40 + 2 * (16 - 1.75)], abs=0.01)
            assert (await c.call("check_geometry"))["ok"] is True
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_bends_that_a_default_deduction_does_not_fit(tmp_path: Path):
    """3.5 mm is the deduction for 90 degrees; other bends are refused it, and every tool can give them their own value."""

    async def body(c: Session):
        sheet = {"thickness": 2, "bend_radius": 2, "bend_deduction": 3.5}
        await _part(c, "plane:Top", _rect([-50, -30], [50, 30]))
        try:
            await c.call("sheet_metal_base", **sheet)
            before = await _names(c)
            assert "own k_factor" in await c.fails("edge_flange", edges=["edge@0,0,30"], length=25, angle=60)
            assert "own k_factor" in await c.fails("jog", line=[[0, 0, -30], [0, 0, 30]], fixed=[-30, 0, 0], offset=5)
            assert await _names(c) == before
            miter = await c.call("miter_flange", edges=["edge@0,0,-30"], length=20, k_factor=0.42)
            tab = await c.call("edge_flange", edges=["edge@0,0,30"], length=25, angle=60, bend_allowance=3)
            assert miter["k_factor"] == 0.42 and tab["k_factor"] == pytest.approx((3 / (pi / 3) - 2) / 2, abs=1e-4)
            info = await c.call("flat_pattern", bend_schedule=True)
            rows = {b["angle"]: (b["k_factor"], b["bend_allowance"]) for b in info["bend_schedule"]}
            assert rows == {90: pytest.approx((0.42, pi / 2 * 2.84), abs=1e-3), 60: pytest.approx((0.4324, 3), abs=1e-3)}
            # each flange less its deduction; leaning by 60 degrees one starts 2 tan(30) before the edge and is as much longer outside
            assert info["flat_size_mm"] == pytest.approx([60 + 22 - (8 - pi / 2 * 2.84) + 25 - (8 * tan(radians(30)) - 3), 100], abs=0.01)
            await c.call("close_document")

            await _part(c, "plane:Top", _rect([-60, -20], [60, 20]))
            await c.call("sheet_metal_base", **sheet)
            jogged = await c.call("jog", line=[[0, 0, -20], [0, 0, 20]], fixed=[-50, 0, 0], offset=5, angle=45, k_factor=0.42)
            assert jogged["offset"] == pytest.approx(5, abs=0.01) and jogged["k_factor"] == 0.42
            await c.call("close_document")

            await _part(c, "plane:Top", _rect([-60, -20], [60, 20]))
            await c.call("sheet_metal_base", **sheet)
            await _sketch(c, "face@-50,0,0", _line([0, -20], [0, 20]))
            assert "own k_factor" in await c.fails("sketched_bend", fixed=[-50, 0, 0], angle=60)
            bent = await c.call("sketched_bend", fixed=[-50, 0, 0], angle=60, bend_deduction=1.6189)
            info = await c.call("flat_pattern", bend_schedule=True)
            assert bent["k_factor"] == pytest.approx(0.432, abs=1e-3) and info["bend_schedule"][0]["k_factor"] == bent["k_factor"]
            assert info["flat_size_mm"] == pytest.approx([120, 40], abs=0.01)
            hemmed = await c.call("hem", edges=["edge@-60,0,0"], kind="open", length=8, gap=1)
            assert "give k_factor" in hemmed["warning"]
            assert (await c.call("flat_pattern", bend_schedule=True))["bends"] == 2  # a hem's row does not stop the list
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_stubs_shorter_than_they_are_wide(tmp_path: Path):
    """Their longest edge runs across them: caps go on the ends, not on drilled walls, and an end trim moves the end."""

    async def body(c: Session):
        await _part(c, "plane:Front", _line([0, 0], [50, 0]), _line([0, 200], [60, 200]), _line([0, 400], [300, 400]))
        try:
            made = await c.call("structural_member", shape="square_tube", size=[60, 3])
            assert sorted(i["length_mm"] for i in made["cut_list"]) == [50, 60, 300]
            await _sketch(c, "plane:Front", {"type": "circle", "center": [25, 0], "diameter": 8})
            await c.call("extrude", cut=True, end="through_all_both")
            caps = await c.call("end_cap", thickness=4)
            assert [x["volume_mm3"] for x in caps["caps"]] == pytest.approx([60 * 60 * 4] * 6) and "warning" not in caps
            assert (await c.call("bounding_box"))["size"] == pytest.approx([308, 460, 60], abs=1e-3)
            assert "No open tube ends" in await c.fails("end_cap")
            await c.call("close_document")

            await _part(c, "plane:Front", _line([120, -100], [120, 100]))
            await c.call("structural_member", shape="square_tube", size=[40, 3])
            post = (await c.call("list_bodies"))["bodies"][0]["name"]
            await _sketch(c, "plane:Front", _line([80, 0], [130, 0]))
            await c.call("structural_member", shape="square_tube", size=[60, 3])
            stub = next(b["name"] for b in (await c.call("list_bodies"))["bodies"] if b["name"] != post)
            trimmed = await c.call("trim_members", members=[stub], to=[post], corner="end")
            assert trimmed["members"] == [{"member": stub, "moved_mm": -30}]
            assert sorted(i["length_mm"] for i in trimmed["cut_list"]) == [20, 200]
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_profiles_face_the_right_way(tmp_path: Path):
    """Angles turned, mirrored and lined up as asked, groups each by their own angle, and gaps for the weld."""

    async def body(c: Session):
        angle = {"shape": "angle", "size": [60, 40, 5]}
        await _part(c, "plane:Front", _rect([0, 0], [300, 200]))
        try:
            frame = await c.call("structural_member", align_to=[0, 0, 1], **angle)  # leg1 off the plane of the frame, leg2 around it
            assert (await c.call("bounding_box"))["size"][2] == pytest.approx(60)
            assert [a["x"] for a in frame["profile_axes"]] == [[0, 0, 1]] * 4 and sum(len(a["members"]) for a in frame["profile_axes"]) == 4
            box = await c.call("bounding_box")
            low, high = (0, 300) if box["min"][0] == 0 else (-40, 340)  # leg2 inside or outside the lines, by the way they were drawn
            assert (box["min"][0], box["max"][0]) == pytest.approx((low, high)) and box["min"][2] == pytest.approx(0)
            await c.call("close_document")

            # a beam and a post that ends on it: two groups, whose channels open up and to the right
            await _part(c, "plane:Front", _line([0, 0], [300, 0]), _line([100, 200], [100, 0]))
            before = await _names(c)
            channel = {"shape": "channel", "size": [60, 30, 4], "gap": 2}
            assert "runs along a member" in await c.fails("structural_member", align_to=[1, 0, 0], **channel)
            assert await _names(c) == before
            made = await c.call("structural_member", align_to=[1, 1, 0], **channel)
            assert sorted(a["x"] for a in made["profile_axes"]) == [[0, 1, 0], [1, 0, 0]]
            assert (await c.call("bounding_box"))["max"] == pytest.approx([300, 200, 30], abs=1e-3)
            assert (await c.call("measure", refs=["face@100,150,0"]))["area_mm2"] > 0  # the post's web stands on the line
            assert sorted(i["length_mm"] for i in made["cut_list"]) == pytest.approx([200 - 4 - 2, 300], abs=0.01)
            await c.call("close_document")

            await _part(c, "plane:Front", {"type": "polyline", "points": [[0, 0], [300, 0], [300, 200]]})
            tube = await c.call("structural_member", shape="square_tube", size=[40, 3], corner="butt", gap=3, locate=[0, 20])
            assert tube["volume_mm3"] == pytest.approx((40**2 - 34**2) * (320 + 200 - 20 - 3))
            box = await c.call("bounding_box")
            assert (box["min"][2], box["max"][2]) == pytest.approx((-40, 0)) and tube["cut_list"][0]["description"] == "SQUARE TUBE 40 X 40 X 3"
            await c.call("close_document")

            await _part(c, "3d", _line([0, 0, 0], [300, 0, 0]), _line([300, 0, 0], [300, 200, 0]), _line([300, 200, -250], [300, 200, 0]))
            chain = await c.call("structural_member", mirror="vertical", angle=30, **angle)
            assert len(chain["profile_axes"]) == 3 and not any("unknown" in a for a in chain["profile_axes"])
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_profile_file_with_several_sizes(tmp_path: Path):
    """A size of a profile file by its configuration, described with it, so that a saw plan keeps the sizes apart."""

    def save(SW):  # no tool saves a library feature
        doc = SW.active("part")
        doc.ClearSelection2(True)
        doc.Extension.SelectByID2("Sketch1", "SKETCH", 0, 0, 0, False, 0, None, 0)
        silent = SW.C.swSaveAsOptions_Silent | SW.C.swSaveAsOptions_Copy
        for file, name in (("bar", None), ("machined", "Default<As Machined>"), ("plain", "Default")):  # the size that is active in it
            if name and not doc.ShowConfiguration2(name):
                SW.cast(doc.GetConfigurationByName("60x30"), "IConfiguration").Name = name
            assert doc.Extension.SaveAs3(str(tmp_path / f"{file}.sldlfp"), 0, silent, None, None, 0, 0)[0]

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "center_rectangle", "center": [0, 0], "size": [40, 20]}])
            await c.call("modify_sketch", operations=[{"op": "dimension", "items": ["seg@0,-10"], "value": 40}, {"op": "dimension", "items": ["seg@20,0"], "value": 20}])
            await c.call("finish_sketch")
            for name, (w, h) in {"50x25": (50, 25), "60x30": (60, 30)}.items():  # the last one stays active
                await c.call("configurations", action="add", name=name)
                await c.call("set_dimensions", values={"D1@Sketch1": w, "D2@Sketch1": h}, configurations=[name])
            raw(save)
            await c.call("close_document")

            await _part(c, "plane:Front", _line([0, 0], [300, 0]))
            before = await _names(c)
            assert "It has: Default, 50x25, 60x30" in await c.fails("structural_member", profile="bar.sldlfp", profile_config="70x35")
            assert "called 'Default'" in await c.fails("structural_member", profile="bar.sldlfp", profile_config="Default")
            assert await _names(c) == before
            # none named: the size the file was saved with, and once another one was used, that one
            solid, large, small = 0, 60 * 30 * 300, 50 * 25 * 300
            for y, (asked, taken, volume) in enumerate(((None, "60x30", large), ("50x25", "50x25", small), (None, "50x25", small), ("60x30", "60x30", large))):
                if y:
                    await _sketch(c, "plane:Front", _line([0, 200 * y], [300, 200 * y]))
                made = await c.call("structural_member", profile="bar.sldlfp", **({"profile_config": asked} if asked else {}))
                solid += volume
                assert made["volume_mm3"] == pytest.approx(solid) and made["profile_config"] == taken, (asked, made)
                assert ("none was named" in made.get("note", "")) == (asked is None)
            plans = (await c.call("cut_list", stock_length=1000))["saw_plan"]
            assert sorted((p["profile"], p["bars"], sum(x["quantity"] for x in p["cutting"][0]["cuts"])) for p in plans) == [("bar 50x25", 1, 2), ("bar 60x30", 1, 2)]
            for y in (0, 400):  # those of no named size, each cut into an item of its own: the size is still told
                await _sketch(c, "plane:Front", {"type": "circle", "center": [100, y], "radius": 4})
                solid = (await c.call("extrude", cut=True, end="through_all_both"))["volume_mm3"]
            assert sorted(i["description"] for i in (await c.call("cut_list"))["items"]) == ["bar 50x25", "bar 50x25", "bar 60x30", "bar 60x30"]
            for y, (file, taken, volume) in enumerate((("machined", "Default<As Machined>", large), ("plain", "Default", 40 * 20 * 300)), 4):  # names it may refuse
                await _sketch(c, "plane:Front", _line([0, 200 * y], [300, 200 * y]))
                made = await c.call("structural_member", profile=f"{file}.sldlfp")
                solid += volume
                assert made["volume_mm3"] == pytest.approx(solid) and made["profile_config"] == taken, made
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_cut_list_for_buying_and_sawing(tmp_path: Path):
    """Plate sizes, masses, a saw plan, and a description for the member that a cut puts into an item of its own."""

    async def body(c: Session):
        await _part(c, "plane:Front", _line([0, 0], [300, 0]), _line([0, 100], [300, 100]), _line([0, 200], [200, 200]))
        try:
            await c.call("structural_member", shape="rect_tube", size=[40, 30, 3])
            await c.call("end_cap", thickness=4)
            await c.call("set_material", name="6061-T6 (SS)")
            await _sketch(c, "plane:Front", {"type": "circle", "center": [100, 100], "diameter": 8})
            await c.call("extrude", cut=True, end="through_all_both")
            cut = await c.call("cut_list", stock_length=510, save_as="cuts.csv")
            assert "warning" not in cut and all(i["material"] == "6061-T6 (SS)" for i in cut["items"])
            tubes, caps = ([i for i in cut["items"] if ("length_mm" in i) is member] for member in (True, False))
            assert sorted((i["quantity"], i["length_mm"]) for i in tubes) == [(1, 200), (1, 300), (1, 300)]
            assert {i["description"] for i in tubes} == {"RECTANGULAR TUBE 40 X 30 X 3"}
            section = 40 * 30 - 34 * 24
            masses = sorted(i["mass_kg"] for i in tubes)
            assert masses[0] == pytest.approx(section * 200 * 2.7e-6, abs=1e-4) and masses[2] == pytest.approx(section * 300 * 2.7e-6, abs=1e-4)
            assert masses[1] == pytest.approx(masses[2] - 2 * pi * 4**2 * 3 * 2.7e-6, abs=1e-4)
            assert [(i["quantity"], i["size_mm"], i["mass_kg"]) for i in caps] == [(6, [40, 30, 4], pytest.approx(4800 * 2.7e-6, abs=1e-4))]
            assert cut["total_mass_kg"] == pytest.approx((section * 800 - 2 * pi * 16 * 3 + 6 * 4800) * 2.7e-6, abs=2e-3)
            plan, = cut["saw_plan"]
            assert plan["bars"] == 2 and sorted(b["offcut_mm"] for b in plan["cutting"]) == [4, 207]  # 300 + 200 and two cuts of 3; 300
            items, saws = (list(csv.reader(open(p, encoding="utf-8-sig"))) for p in cut["saved"])
            assert len(items) == 5 and items[0][:3] == ["item", "quantity", "description"] and any("40 x 30 x 4" in row for row in items)
            assert len(saws) == 3 and saws[1][3] == "510"
            assert "longer than the stock" in (await c.call("cut_list", stock_length=250))["warning"]

            # a member cut after that goes straight to a drawing, where its row is described too
            await _sketch(c, "plane:Front", {"type": "circle", "center": [50, 0], "diameter": 10})
            await c.call("extrude", cut=True, end="through_all_both")
            await c.call("save_document", path="bench.sldprt")
            d = await c.call("create_drawing", sheet="A3", isometric=False)
            table = await c.call("drawing_table", kind="cut_list", view=d["views"][0]["name"])
            assert sorted(row[2] for row in table["rows"][1:]) == ["END CAP 4 THK"] + ["RECTANGULAR TUBE 40 X 30 X 3"] * 3
            await c.call("close_document")
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_loose_inputs_are_put_right_or_refused(tmp_path: Path):
    """An open profile needs a depth and a closed outline takes none; a jog's line may lie a little off the face and its
    fixed point on the other side; a forming tool file is not replaced unasked."""

    async def body(c: Session):
        await _part(c, "plane:Front", {"type": "polyline", "points": [[0, 30], [0, 0], [50, 0]]})
        try:
            before = await _names(c)
            assert "is an open profile: give depth" in await c.fails("sheet_metal_base", thickness=2, bend_radius=2)
            assert await _names(c) == before
            await c.call("close_document")
            await _part(c, "plane:Top", _rect([-60, -20], [60, 20]))
            assert "leave out depth" in await c.fails("sheet_metal_base", thickness=2, bend_radius=2, depth=10)
            await c.call("sheet_metal_base", thickness=2, bend_radius=2)
            before = await _names(c)
            assert "off the face" in await c.fails("jog", line=[[0, 0, -20], [0, 0, 20]], fixed=[-30, 5, 0], offset=5, angle=45)
            assert "did not form" in await c.fails("jog", line=[[59, 0, -20], [59, 0, 20]], fixed=[-30, 0, 0], offset=5, angle=45)
            assert await _names(c) == before and "No sketch is open" in await c.fails("list_sketch")
            jogged = await c.call("jog", line=[[0, 0.3, -20], [0, -0.2, 20]], fixed=[-30, -2, 0], offset=5, angle=45)
            assert jogged["offset"] == pytest.approx(5, abs=0.01)
            await c.call("close_document")

            await _part(c, "plane:Top", _rect([-20, -20], [20, 20]))
            await c.call("extrude", depth=5)
            await _sketch(c, "face@0,5,0", {"type": "circle", "center": [0, 0], "diameter": 16})
            await c.call("extrude", depth=3)
            (tmp_path / "punch.sldftp").write_text("the shop's own")
            tool = {"stopping_face": "face@15,5,15", "save_as": "punch.sldftp"}
            assert "already exists" in await c.fails("create_forming_tool", **tool)
            assert (tmp_path / "punch.sldftp").read_text() == "the shop's own"
            await c.call("create_forming_tool", overwrite=True, **tool)
            assert (tmp_path / "punch.sldftp").stat().st_size > 1000
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_lofted_bend_side_does_not_follow_the_drawing_direction(tmp_path: Path):
    """A straight duct along a rounded rectangle of 80 x 60: 1.5 mm sheet makes it 83 x 63 outside the outline and leaves it 80 x 60 inside it,
    rolled or bent, whichever way each of the two outlines was drawn."""

    async def duct(c: Session, height: float, *outlines: dict) -> list[str]:
        await c.call("new_document", kind="part")
        await _sketch(c, "plane:Top", outlines[0])
        plane = await c.call("ref_plane", mode="offset", refs=["plane:Top"], distance=height)
        await _sketch(c, f"plane:{plane['feature']}", outlines[1])
        return [s["name"] for s in (await c.call("list_features"))["features"] if s["type"] == "ProfileFeature"]

    def rectangle(ccw: bool) -> dict:  # open by 1 mm in the middle of one side
        corners = [[0.5, -30], [40, -30], [40, 30], [-40, 30], [-40, -30], [-0.5, -30]]
        return {"type": "polyline", "points": corners if ccw else corners[::-1], "radius": 10}

    def ring(r: float, ccw: bool) -> dict:
        ends = [[0.5, -sqrt(r * r - 0.25)], [-0.5, -sqrt(r * r - 0.25)]]
        return {"type": "arc", "center": [0, 0], "start": ends[0 if ccw else 1], "end": ends[1 if ccw else 0], "direction": "ccw" if ccw else "cw"}

    async def body(c: Session):
        found = []
        for how in ({"method": "formed"}, {"method": "bent", "bend_radius": 2}):
            for ways in ((True, True), (False, False), (True, False)):
                for outside in (True, False):
                    two = await duct(c, 50, *(rectangle(w) for w in ways))
                    try:
                        made = await c.call("lofted_bend", profiles=two, thickness=1.5, outside=outside, **how)
                        size = (await c.call("bounding_box"))["size"]
                        found.append((how["method"], ways, outside, made.get("thickness_side"), [round(size[0], 2), round(size[2], 2)]))
                    finally:
                        await c.call("close_document")
        wanted = [(*f[:3], "outside" if f[2] else "inside", [83.0, 63.0] if f[2] else [80.0, 60.0]) for f in found]
        assert found == wanted

        def cone(parts: int, outside: bool) -> float:
            """Volume of a bent cone: flat walls on the chords of equal parts of both rings, and a bend of 2 mm inside radius along each ridge between
            two of them, which leaves the walls out as far as its tangents reach from the ridge."""
            big, small = ((pi - asin(0.5 / r)) / parts for r in (50, 30))
            walls = parts * (50 * sin(big) + 30 * sin(small)) * hypot(80, 50 * cos(big) - 30 * cos(small)) * 1.5
            return walls + (parts - 1) * hypot(80, 20) * (big * (3.5**2 - 2**2) - 2 * (2 if outside else 3.5) * tan(big) * 1.5)

        for ccw in (True, False):
            two = await duct(c, 80, ring(50, ccw), ring(30, ccw))
            try:
                # with the thickness inside, three walls are too few: the hint names what helps, and it does
                before = await _names(c)
                assert "more bends_per_corner" in await c.fails("lofted_bend", profiles=two, thickness=1.5, method="bent", bend_radius=2, outside=False)
                assert await _names(c) == before
                outside = ccw  # each way round once, on the other side
                made = await c.call("lofted_bend", profiles=two, thickness=1.5, method="bent", bend_radius=2, bends_per_corner=3 if outside else 15, outside=outside)
                assert made["thickness_side"] == ("outside" if outside else "inside") and made["bends"] == (2 if outside else 14), made
                assert made["volume_mm3"] == pytest.approx(cone(3 if outside else 15, outside), rel=2e-3)
            finally:
                await c.call("close_document")

    run(tmp_path, body)


def test_fold_and_unfold_one_of_two_sheets(tmp_path: Path):
    """Two sheets with a flange each. A call for one leaves the other alone, though unfolding and folding rename the bodies; an unfolded sheet is not measured."""

    async def body(c: Session):
        await _part(c, "plane:Top", _rect([-50, -30], [50, 30]))
        try:
            await c.call("sheet_metal_base", thickness=2, bend_radius=2, k_factor=0.5)
            await c.call("edge_flange", edges=["edge@0,0,30"], length=25)
            await _sketch(c, "plane:Top", _rect([100, -20], [180, 20]))
            await c.call("sheet_metal_base", thickness=1, bend_radius=1, k_factor=0.5)
            await c.call("edge_flange", edges=["edge@140,0,20"], length=15)
            await c.call("save_document", path="two.sldprt")
            solid = await _volume(c)

            async def sheets() -> dict:
                return {b["thickness"]: b for b in (await c.call("flat_pattern"))["bodies"]}

            was, tree = await sheets(), await _names(c)
            assert "is not a visible sheet metal body" in await c.fails("flat_pattern", action="unfold", body="body:Nope")
            assert f"not of body:{was[1]['body']}" in await c.fails("flat_pattern", action="unfold", body=f"body:{was[1]['body']}", fixed="face@-20,0,0")
            assert await _names(c) == tree
            for t in (2, 1):
                made = await c.call("flat_pattern", action="unfold", body=f"body:{was[t]['body']}")
                assert len(made["unfolded"]) == 1 and made["body"] == (await sheets())[t]["body"]
            assert "still unfolded" in await c.fails("dfm_check", process="sheet_metal")

            now, tree = await sheets(), await _names(c)
            assert "is not a sheet metal body of this part" in await c.fails("flat_pattern", action="fold", body="body:Nope", export="one.dxf")
            assert await _names(c) == tree and not (tmp_path / "one.dxf").exists()
            back = await c.call("flat_pattern", action="fold", body=f"body:{now[1]['body']}", export="one.dxf")
            assert len(back["folded"]) == len(back["unfolded"]) == 1 and back["folded"] != back["unfolded"] and (tmp_path / "one.dxf").exists()
            assert back["flat_size_mm"] == pytest.approx(was[1]["flat_size_mm"], abs=0.01)
            rest = await c.call("flat_pattern", action="fold")
            assert rest["folded"] == back["unfolded"] and "unfolded" not in rest
            assert await _volume(c) == pytest.approx(solid, abs=0.5)
            assert "still unfolded" not in str(await c.call("dfm_check", process="sheet_metal"))

            one = f"body:{(await sheets())[2]['body']}"  # a file that cannot be written leaves the part formed
            with open(tmp_path / "one.dxf"):
                assert "could not be replaced" in await c.fails("flat_pattern", action="flatten", body=one, export="one.dxf")
            assert (await c.call("flat_pattern"))["state"] == "formed"
            assert (await c.call("flat_pattern", action="flatten", body=one, export="one.dxf"))["state"] == "flat"
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_cope_of_two_tubes_of_one_size(tmp_path: Path):
    """40 x 2 on 40 x 2: over its section the post loses what lies in the main tube, and at its sides nothing; the template begins on the main tube's axis."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            ends = {}
            for name, a, b in (("main", [-150, 0, 0], [150, 0, 0]), ("post", [0, 0, 0], [0, 200, 0])):
                await _sketch(c, "3d", _line(a, b))
                ends[name] = (await c.call("structural_member", shape="round_tube", size=[40, 2]))["profile_axes"][0]["members"][0]
            made = await c.call("trim_members", members=[ends["post"]], to=[ends["main"]], corner="end", template="cope.csv")
            rings, steps = [18 + 0.25 * (k + 0.5) for k in range(8)], [2 * pi * (i + 0.5) / 400 for i in range(400)]
            inside = sum(sqrt(400 - (r * sin(p)) ** 2) * r for r in rings for p in steps) * 0.25 * 2 * pi / 400
            assert made["members"][0]["volume_mm3"] == pytest.approx(200 * pi * (20**2 - 18**2) - inside, abs=5)
            told = made["template"]
            tube = told["tubes"][0]
            assert (tube["circumference_mm"], tube["depth_mm"]) == (pytest.approx(40 * pi, abs=1e-3), pytest.approx(20, abs=0.1))
            assert tube["start_mm"] == pytest.approx([20, 20, 0], abs=0.01) and "counterclockwise" in told["wrap"]
            with open(tmp_path / "cope.csv", newline="", encoding="utf-8-sig") as file:
                rows = [[float(x) for x in r[2:4]] for r in list(csv.reader(file))[1:]]
            assert [r[1] for r in rows] == pytest.approx([20 * abs(cos(x / 20)) for x, _ in rows], abs=0.1)
        finally:
            await c.call("close_document")

    run(tmp_path, body)
