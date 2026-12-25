"""Sheet metal and weldments against a real SolidWorks: volumes, lengths, positions and what a refused call leaves."""

from __future__ import annotations

from math import pi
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
            assert one["bends"] == 0 and len(_dxf_entities(tmp_path / "one.dxf")) == 4
            dimple = await c.call("forming_tool", tool_name="dimple", position=[140, 0, 0])
            await c.call("save_document")
            await c.call("flat_pattern", body=dimple["feature"], export="one.dxf")  # the body takes its last feature's name
            assert len(_dxf_entities(tmp_path / "one.dxf")) > 4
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
