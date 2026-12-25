"""Reading features from geometry, picks in a picture and the selection against a real SolidWorks.
Run with: pytest -m integration tests/test_integration_recognize.py"""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()


async def outline(c: Session, on: str, *entities: dict, coords: str = "sketch") -> str:
    """A finished sketch with the given entities; returns its name."""
    await c.call("start_sketch", on=on)
    await c.call("sketch", entities=list(entities), coords=coords)
    return (await c.call("finish_sketch"))["sketch"]


async def block(c: Session, x: float, z: float, y: float) -> None:
    """A new part with a block x by z on the Top plane, y high, in its middle."""
    await c.call("new_document", kind="part")
    await outline(c, "plane:Top", {"type": "center_rectangle", "center": [0, 0], "size": [x, z]})
    await c.call("extrude", depth=y)


def sizes(found: dict) -> dict:
    """What was read without the parts that depend on how the faces are cut and named."""
    leave = ("features", "faces", "floor", "top", "rim_face", "along", "centres", "positions", "face_counts")
    return {k: sorted(({a: b for a, b in x.items() if a not in leave} | {"at": sorted(x.get("positions", []))} for x in v), key=str) if isinstance(v, list) else v
            for k, v in found.items() if k not in leave}


def test_features_of_a_step_file(tmp_path: Path):
    """The same holes, pockets and bosses are read from a part, from its STEP file and from a component, with references
    and positions the direct editing tools take."""

    async def body(c: Session):
        await block(c, 120, 80, 20)
        try:
            await c.call("hole", size="Ø6.6", positions=[[x, 20, z] for x in (-50, 50) for z in (-30, 30)])
            await c.call("hole", size="M6", kind="counterbore", positions=[[x, 20, -25] for x in (-20, 0, 20)])
            await c.call("hole", size="M5", kind="countersink", positions=[[-20, 20, 25]])
            await c.call("hole", size="M6", kind="tapped", positions=[[20, 20, 25]], depth=12)
            await c.call("hole", size="Ø8.0", positions=[[60, 10, 0]], depth=15)
            await outline(c, "face@0,20,0", {"type": "rounded_rectangle", "corner1": [-30, -8], "corner2": [0, 8], "radius": 3},
                          {"type": "slot", "start": [15, 0], "end": [35, 0], "width": 8})
            await c.call("extrude", cut=True, depth=6)
            await outline(c, "face@-59,20,0", {"type": "circle", "center": [-45, 0], "radius": 6})
            await c.call("extrude", depth=9)
            native = await c.call("recognize_features")
            holes = {(h["kind"], h["diameter"], h["count"]): h for h in native["holes"]}
            # the largest group first, and of two as large the smaller diameter
            assert list(holes) == [("plain", 6.6, 4), ("counterbore", 6.6, 3), ("plain", 5.0, 1), ("countersink", 5.5, 1), ("plain", 8.0, 1)]
            thru, cb, tap, csk, side = holes.values()
            assert [thru["through"], thru["depth"], thru["direction"], thru["fits"]] == [True, 20, [0, -1, 0], ["M6 clearance, normal"]]
            assert [cb["head_diameter"], cb["head_depth"], cb["depth"], cb["through"]] == [11, 6.4, 20, True]
            assert [csk["head_diameter"], csk["head_angle"], csk["through"]] == [11.2, 90, True]
            # a drill point must not make a blind hole look like one that goes through
            assert [[h["depth"], h["through"], h["bottom"]] for h in (tap, side)] == [[12, False, "118 deg point"], [15, False, "118 deg point"]]
            assert side["positions"] == [[60, 10, 0]] and side["direction"] == [-1, 0, 0] and "M6 tap drill" in tap["fits"]
            pocket, slot = sorted(native["pockets"], key=lambda p: p["shape"])
            assert [pocket["size"], pocket["corner_radius"], pocket["depth"], pocket["centre"], pocket["through"]] == [[30, 16], 3, 6, [-15, 20, 0], False]
            assert [slot["shape"], slot["size"], slot["depth"], slot["centre"]] == ["slot", [28, 8], 6, [25, 20, 0]]
            (boss,) = native["bosses"]
            assert [boss["shape"], boss["diameter"], boss["height"], boss["centre"]] == ["circle", 12, 9, [-45, 20, 0]]
            # walls, steps, cones and floors: 4 + 9 + 2 + 2 + 2 of the holes, 9 + 5 of the pocket and the slot, 2 of the boss; and the block
            assert native["face_counts"] == {"all": 41, "in_features": 35, "outside": 6, "not_recognised": 0} and "skipped" not in native
            await c.call("save_document", path="plate.sldprt")
            await c.call("export", path="plate.step")
        finally:
            await c.call("close_document", save=False)
        await c.call("import_file", path="plate.step")  # every round wall is in two halves there
        try:
            found = await c.call("recognize_features")
            assert sizes(found) == sizes(native)
            assert [found["face_counts"][k] for k in ("outside", "not_recognised")] == [6, 0] and "skipped" not in found
            before = (await c.call("mass_properties"))["volume_mm3"]
            cb = next(h for h in found["holes"] if h["kind"] == "counterbore")
            gone = await c.call("delete_faces", faces=cb["faces"])
            assert gone["volume_change_mm3"] == pytest.approx(3 * math.pi * (5.5**2 * 6.4 + 3.3**2 * 13.6), rel=1e-5)
            assert (await c.call("hole", size="M6", kind="counterbore", positions=cb["positions"]))["volume_mm3"] == pytest.approx(before)
            pocket = next(p for p in found["pockets"] if p["shape"] == "rectangle")
            gone = await c.call("delete_faces", faces=pocket["faces"])
            assert gone["volume_change_mm3"] == pytest.approx(6 * (30 * 16 - (4 - math.pi) * 9), rel=1e-5)
        finally:
            await c.call("close_document", save=False)
        await c.call("new_document", kind="assembly")
        try:
            for x in (0, 100):
                await c.call("insert_component", path="plate.sldprt", position=[x, 0, 0])
            assert "component=" in await c.fails("recognize_features")
            moved = await c.call("recognize_features", component="plate-2", kinds=["holes"])
            assert "pockets" not in moved
            for a, b in zip(native["holes"], moved["holes"]):
                assert [[p[0] + 100, *p[1:]] for p in a["positions"]] == [pytest.approx(p) for p in b["positions"]]
            ref = moved["holes"][0]["faces"][0]
            assert ref.startswith("face@plate-2/") and (await c.call("measure", refs=[ref]))["diameter_mm"] == 6.6
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_holes_of_other_shapes(tmp_path: Path):
    """Holes in a round wall, a bore with a keyway, a ring groove, a drafted hole, a window and a filleted pocket."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await outline(c, "plane:Front", *({"type": "circle", "center": [0, 0], "radius": r} for r in (20, 15)))
            await c.call("extrude", depth=60)
            s, k = 20 * math.sin(2 * math.pi / 3), 20 * math.cos(2 * math.pi / 3)
            await c.call("hole", size="Ø8.0", positions=[[0, 20, 15], [s, k, 15], [-s, k, 15]], end="up_to_next")  # through one wall each
            assert (await c.call("recognize_features"))["face_counts"] == {"all": 7, "in_features": 4, "outside": 3, "not_recognised": 0}
            found = (await c.call("recognize_features", kinds=["holes"]))["holes"]
            bore = [h for h in found if h["diameter"] == 30]
            radial = [h for h in found if h["diameter"] == 8]
            assert len(bore) == 1 and bore[0]["depth"] == 60 and bore[0]["through"] is True
            assert len(radial) == 3 and all(h["through"] and h["depth"] == pytest.approx(5, abs=1e-3) for h in radial)
            assert sorted(h["positions"][0] for h in radial) == [pytest.approx(p, abs=2e-3) for p in ([-s, k, 15], [0, 20, 15], [s, k, 15])]
        finally:
            await c.call("close_document", save=False)
        await block(c, 200, 100, 30)
        try:
            top = "face@0,30,45"
            await outline(c, top, {"type": "circle", "center": [-70, 0], "radius": 10})
            await c.call("extrude", cut=True, end="through_all")
            await outline(c, top, {"type": "center_rectangle", "center": [-60, 0], "size": [6, 6]})
            await c.call("extrude", cut=True, end="through_all")
            await outline(c, top, *({"type": "circle", "center": [-20, 0], "radius": r} for r in (15, 12)))
            await c.call("extrude", cut=True, depth=2.4)
            await outline(c, top, {"type": "circle", "center": [30, 20], "radius": 8})
            await c.call("extrude", cut=True, end="through_all", draft=3)
            await outline(c, top, {"type": "center_rectangle", "center": [30, -20], "size": [24, 14]})
            await c.call("extrude", cut=True, end="through_all")
            await outline(c, top, {"type": "circle", "center": [70, 0], "radius": 12})
            await c.call("extrude", cut=True, depth=10)
            await c.call("fillet", edges=["edge@82,20,0"], radius=2)
            await c.call("chamfer", edges=["edge@82,30,0"], distance=1)
            for _ in range(2):  # as modelled, then from its STEP file
                found = await c.call("recognize_features")
                holes = {h["kind"] + str(round(h["diameter"])): h for h in found["holes"]}
                assert set(holes) == {"plain20", "ring_groove30", "tapered16", "plain24"} or set(holes) == {"plain20", "ring_groove30", "tapered13", "plain24"}
                assert holes["plain20"]["wall_deg"] == pytest.approx(360 - 2 * math.degrees(math.asin(0.3)), abs=0.01) and holes["plain20"]["through"] is True
                assert [holes["ring_groove30"][k] for k in ("inner_diameter", "depth", "through")] == [24, 2.4, False]
                cup = holes["plain24"]
                assert [cup["depth"], cup["bottom"], cup["corner_radius"], cup["chamfer"]] == [10, "rounded", 2, {"diameter": 26, "angle": 90}]
                taper = next(h for h in holes.values() if h["kind"] == "tapered")
                assert taper["head_angle"] == pytest.approx(6) and taper["head_diameter"] - taper["diameter"] == pytest.approx(2 * 30 * math.tan(math.radians(3)), abs=2e-3)
                window, keyed = sorted(found["pockets"], key=lambda p: p["shape"], reverse=True)
                # the bore reaches from x = -80 to -60, its keyway to -57
                assert [keyed["shape"], sorted(keyed["size"]), keyed["depth"], keyed["through"]] == ["other", [20, 23], 30, True] and "listed as one too" in keyed["note"]
                assert [window["through"], window["size"], window["depth"], window["corner_radius"]] == [True, [24, 14], 30, 0] and "floor" not in window
                assert found["bosses"] == [] and "skipped" not in found and found["face_counts"]["not_recognised"] == 0
                await c.call("export", path="odd.step")
                await c.call("close_document", save=False)
                await c.call("import_file", path="odd.step")
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_holes_and_pockets_that_other_cuts_meet(tmp_path: Path):
    """A slanting hole in the side of a blind bore, a bore with two keyways, a ball end, and a pocket with floors at two
    levels and rounded corners at the lower one."""

    async def body(c: Session):
        await block(c, 200, 100, 30)
        try:
            top = "face@0,30,45"
            await outline(c, top, {"type": "circle", "center": [-70, 0], "radius": 10})
            await c.call("extrude", cut=True, depth=20)
            # 4 wide, 45 deg down from the top face at x = -96 to the wall of the bore at x = -80, y = 14: 4 above its floor
            path = await outline(c, "plane:Front", {"type": "line", "from": [-99, 33], "to": [-78, 12]})
            await c.call("sweep", path=path, circular_diameter=4, cut=True)
            await outline(c, top, {"type": "circle", "center": [-20, 0], "radius": 10})
            await c.call("extrude", cut=True, end="through_all")
            await outline(c, top, {"type": "center_rectangle", "center": [-20, 0], "size": [25, 6]})
            await c.call("extrude", cut=True, end="through_all")
            await outline(c, "plane:Front", {"type": "polyline", "points": [[85, 15], [85, 30], [80, 30], [80, 10]]}, {"type": "arc", "center": [80, 15], "start": [80, 10], "end": [85, 15]},
                          {"type": "centerline", "from": [80, 0], "to": [80, 40]})
            await c.call("revolve", cut=True)
            for x, depth in ((0, 5), (10, 12)):
                await outline(c, top, {"type": "rectangle", "corner1": [x, 30, -40], "corner2": [x + 10, 30, -30]}, coords="model")
                await c.call("extrude", cut=True, depth=depth)
            await c.call("fillet", edges=["edge@15,18,-30", "edge@15,18,-40"], radius=2)
            for _ in range(2):  # as modelled, then from its STEP file
                found = await c.call("recognize_features")
                holes = {(h["diameter"], h["depth"]): h for h in found["holes"]}
                assert set(holes) == {(20, 20), (4, 22.627), (20, 30), (10, 15)} and found["hole_count"] == 4
                blind, oil, keyed, ball = (holes[k] for k in ((20, 20), (4, 22.627), (20, 30), (10, 15)))
                assert [blind["through"], blind["bottom"], blind["positions"], oil["through"]] == [False, "flat", [[-70, 30, 0]], True]
                assert keyed["wall_deg"] == pytest.approx(2 * (180 - 2 * math.degrees(math.asin(0.3))), abs=0.01) and keyed["through"] is True
                assert [ball["bottom"], ball["ball_radius"], ball["through"]] == ["ball", 5, False]
                ways, steps = sorted(found["pockets"], key=lambda p: p["shape"])
                assert [ways["shape"], sorted(ways["size"]), ways["depth"], ways["through"]] == ["other", [20, 25], 30, True] and "listed as one too" in ways["note"]
                assert [sorted(steps["size"]), steps["depth"], steps["levels"], steps["floor_radius"], steps["centre"]] == [[10, 20], 12, [5, 12], 2, [10, 30, -35]]
                assert [found["face_counts"][k] for k in ("outside", "not_recognised")] == [6, 0] and "skipped" not in found and found["bosses"] == []
                await c.call("export", path="met.step")
                await c.call("close_document", save=False)
                await c.call("import_file", path="met.step")
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_bodies_that_touch_and_pockets_that_widen(tmp_path: Path):
    """One hole through two bodies is a hole in each of them; a T-slot is listed as not recognised, and as a pocket with the
    depth of its mouth once its ends are shut."""

    async def body(c: Session):
        await block(c, 60, 60, 10)
        try:
            await outline(c, "face@0,10,0", {"type": "center_rectangle", "center": [0, 0], "size": [60, 60]})
            await c.call("extrude", depth=10, merge=False)
            for x, depth in ((-5, 18), (5, 25)):  # 8 deep in the lower body, and right through both
                await outline(c, "face@25,20,25", {"type": "circle", "center": [x, 0], "radius": 3})
                await c.call("extrude", cut=True, depth=depth)
            found = await c.call("recognize_features", kinds=["holes"])
            assert found["hole_count"] == 4 and len({h["body"] for h in found["holes"]}) == 2
            assert sorted([h["depth"], h["through"], h["count"]] for h in found["holes"]) == [[8, False, 1], [10, True, 1], [10, True, 2]]
        finally:
            await c.call("close_document", save=False)
        await c.call("new_document", kind="part")
        try:
            await outline(c, "plane:Front", {"type": "polyline", "closed": True, "points": [
                [-40, 0], [40, 0], [40, 20], [5, 20], [5, 15], [10, 15], [10, 8], [-10, 8], [-10, 15], [-5, 15], [-5, 20], [-40, 20]]})
            await c.call("extrude", depth=30)
            found = await c.call("recognize_features")
            assert found["face_counts"] == {"all": 14, "in_features": 0, "outside": 7, "not_recognised": 7}
            assert [s["face_count"] for s in found["skipped"]] == [7] and "open slot" in found["skipped"][0]["why"]
            assert (await c.call("measure", refs=[found["skipped"][0]["face"]]))["area_mm2"] in [pytest.approx(30 * v) for v in (5, 7, 20)]
            for z in (0, 30):
                await outline(c, "plane:Front", {"type": "rectangle", "corner1": [-40, 0], "corner2": [40, 20]})
                await c.call("extrude", depth=5, reverse=z == 0, start_offset=z)
            found = await c.call("recognize_features")
            (p,) = found["pockets"]
            assert [sorted(p["size"]), p["depth"], p["through"]] == [[10, 30], 5, False] and "closed chamber that goes down to 12 mm" in p["note"]
            assert found["face_counts"] == {"all": 15, "in_features": 4, "outside": 6, "not_recognised": 5}
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def picture(images: list):
    """A screenshot as PIL sees it."""
    import base64
    import io

    from PIL import Image

    return Image.open(io.BytesIO(base64.b64decode(images[0].data))).convert("RGB")


async def pixel_of(c: Session, size: list[int], *points: list[float]) -> list[list[float]]:
    """The pixels of points on a flat face seen square on in the middle of the last screenshot, by the places of two picks on it."""
    x, y = size[0] / 2, size[1] / 2
    a, b = (p["point"] for p in (await c.call("selection", action="pick", points=[[x - 60, y - 60], [x + 60, y + 60]]))["picks"])
    across, down = (i for i in range(3) if abs(b[i] - a[i]) > 1e-6)  # right for the views used here: x to the right
    return [[x - 60 + 120 * (p[across] - a[across]) / (b[across] - a[across]), y - 60 + 120 * (p[down] - a[down]) / (b[down] - a[down])] for p in points]


def test_picks_in_a_picture_of_a_part(tmp_path: Path):
    """Pixels of a screenshot lead to the faces, edges and corners seen there, until the model or the view changes; the
    user's selection stays as it is."""

    async def body(c: Session):
        assert "No document is open" in await c.fails("selection", action="pick", points=[[1, 1]])
        await block(c, 100, 60, 20)
        try:
            assert "screenshot" in await c.fails("selection", action="pick", points=[[1, 1]])
            await c.call("hole", size="Ø8.0", positions=[[20, 20, 0]])
            pick = lambda *points, kind="face": c.call("selection", action="pick", points=[list(p) for p in points], kind=kind)
            meta, images = await c.call("screenshot", view="top")
            im = picture(images)
            is_model = lambda x, y: max(abs(a - b) for a, b in zip(im.getpixel((x, y)), im.getpixel((1, y)))) > 12
            seen, rows = [x for x in range(im.width) if is_model(x, 200)], [y for y in range(im.height) if is_model(500, y)]
            left, right = seen[0], seen[-1]  # the outline in the picture is where the model begins and ends; it need not be in the middle
            there = [-50 + 100 * (500 - left) / (right + 1 - left), 20, -30 + 60 * (350 - rows[0]) / (rows[-1] + 1 - rows[0])]
            top, *beside = (await pick((500, 350), (left + 3, 200), (right - 3, 200), (left - 3, 200), (right + 3, 200), (2, 2)))["picks"]
            assert [top["type"], top["normal"], top["point"][1]] == ["plane", [0, 1, 0], 20] and top["point"] == [pytest.approx(v, abs=0.25) for v in there]
            assert [p["hit"] for p in beside] == [True, True, False, False, False]
            assert [beside[0]["point"][0], beside[1]["point"][0]] == [pytest.approx(-50, abs=0.6), pytest.approx(50, abs=0.6)]
            hole, corner, middle = await pixel_of(c, meta["size"], [20, 20, 0], [-50, 20, 30], [0, 20, 30])
            assert (await pick(hole))["picks"][0]["hit"] is False  # one looks through it
            rim = (await pick((hole[0] + 4 * (right - left) / 100, hole[1] + 2), kind="edge"))["picks"][0]
            assert rim["reference"] == "edge@16,20,0" or rim["radius"] == 4 and rim["center"] == [20, 20, 0]
            assert (await pick((middle[0] + 1, middle[1] - 2), kind="edge"))["picks"][0]["reference"] == "edge@0,20,30"
            near, far = (await pick((corner[0] + 1, corner[1] - 1), (500, 350), kind="vertex"))["picks"]
            assert near["reference"] == "vertex@-50,20,30" and near["pixels_away"] <= 2 and far["hit"] is False

            meta, _ = await c.call("screenshot", view="isometric")
            grid = [[x, y] for x in range(20, 1000, 20) for y in range(15, 700, 20)]
            found = [p for p in (await pick(*grid))["picks"] if p["hit"]]
            faces = {p["reference"]: p for p in found}
            assert len(faces) == 4 and [p["radius"] for p in faces.values() if p["type"] == "cylinder"] == [4]
            assert sorted(p["normal"] for p in faces.values() if p["type"] == "plane") == [[0, 0, 1], [0, 1, 0], [1, 0, 0]]
            for ref, p in faces.items():  # what a pick gives is taken by the other tools
                assert (await c.call("measure", refs=[ref]))["area_mm2"] == pytest.approx(p["area_mm2"], abs=0.006)  # measure gives two decimals

            shown = ["face@0,20,20", "edge@0,20,30"]
            await c.call("selection", action="show", refs=shown)
            was = await c.call("selection")
            assert [i["reference"] for i in was["items"]] == [next(r for r, p in faces.items() if p.get("normal") == [0, 1, 0]), "edge@0,20,30"]
            await pick((500, 350))
            await pick((500, 350), kind="edge")
            assert await c.call("selection") == was
            _, images = await c.call("screenshot", view="current", zoom_to_fit=False)
            blue = sum(1 for r, g, b in picture(images).getdata() if r < 90 and g > 120 and b > 180)
            assert (await c.call("selection", action="clear"))["count"] == 0 == (await c.call("selection"))["count"]
            _, images = await c.call("screenshot", view="current", zoom_to_fit=False)
            assert blue > 2000 + sum(1 for r, g, b in picture(images).getdata() if r < 90 and g > 120 and b > 180)

            for change in ({"name": "set_dimensions", "values": {"D1@Boss-Extrude1": 22}}, {"name": "selection", "action": "show", "refs": ["edge@0,22,30"], "zoom": True}):
                assert (await pick((500, 350)))["picks"][0]["hit"]
                await c.call(change.pop("name"), **change)
                assert "out of date" in await c.fails("selection", action="pick", points=[[500, 350]])
                await c.call("screenshot")
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_numbers_in_a_picture(tmp_path: Path):
    """labels numbers what is seen and says what each number is; the picture without them is the same as before."""

    async def body(c: Session):
        await block(c, 100, 60, 20)
        try:
            await c.call("hole", size="Ø8.0", positions=[[20, 20, 0], [-20, 20, 0]])
            await c.call("hole", size="Ø5.0", positions=[[0, 0, 0]], depth=8)  # from below: not seen from above
            plain, images = await c.call("screenshot", view="isometric", save_as="a.png")
            assert "labels" not in plain and "replaced" not in plain
            before = picture(images)
            meta, images = await c.call("screenshot", view="isometric", labels="faces", save_as="a.png")
            assert meta["replaced"] is True and picture(images).size == before.size and picture(images).tobytes() != before.tobytes()
            assert sum(1 for x in meta["labels"].values() if x["type"] == "plane") == 3 and meta["not_labelled"]["count"] >= 3
            assert list(meta["labels"]) == [str(n) for n in range(1, len(meta["labels"]) + 1)]
            for said in meta["labels"].values():
                assert (await c.call("measure", refs=[said["reference"]])).get("radius_mm") == said.get("radius")
            meta, _ = await c.call("screenshot", view="top", labels="holes")
            assert [[h["diameter"], h["through"]] for h in meta["labels"].values()] == [[8, True]] * 2 and meta["not_labelled"]["count"] == 1
            meta, _ = await c.call("screenshot", view="top", labels=["edge@0,20,30", "face@0,0,20"])
            assert meta["labels"] == {"1": {"reference": "edge@0,20,30"}} and meta["not_labelled"]["references"] == ["face@0,0,20"]
            assert "components" in await c.fails("screenshot", labels="components")
            _, images = await c.call("screenshot", view="isometric")
            assert picture(images).tobytes() == before.tobytes()
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_picks_in_a_picture_of_an_assembly(tmp_path: Path):
    """Two of the same part: a pixel tells which of them is seen, and moving or hiding one makes the picture out of date."""

    async def body(c: Session):
        await block(c, 100, 60, 20)
        try:
            await c.call("save_document", path="p.sldprt")
        finally:
            await c.call("close_document", save=False)
        await c.call("new_document", kind="assembly")
        try:
            for x in (0, 150):
                await c.call("insert_component", path="p.sldprt", position=[x, 0, 0], fix=False)
            pick = lambda *points: c.call("selection", action="pick", points=[list(p) for p in points])
            meta, _ = await c.call("screenshot", view="top", labels="components")
            assert {x["reference"] for x in meta["labels"].values()} == {"comp:p-1", "comp:p-2"}
            left, right, between = (await pick((200, 350), (800, 350), (500, 350)))["picks"]
            assert [left["component"], right["component"], between["hit"]] == ["p-1", "p-2", False]
            assert left["reference"].startswith("face@p-1/") and right["point"][0] > 100 and right["point"][1] == 20
            assert (await c.call("measure", refs=[right["reference"]]))["area_mm2"] == pytest.approx(6000)
            await c.call("selection", action="show", refs=["comp:p-2", right["reference"]])
            items = (await c.call("selection"))["items"]
            assert [[i["kind"], i["reference"]] for i in items] == [["component", "comp:p-2"], ["face", right["reference"]]] and items[1]["component"] == "p-2"
            await c.call("edit_component", components=["p-2"], action="move", offset=[0, 0, 5])
            assert "moved" in await c.fails("selection", action="pick", points=[[200, 350]])
            await c.call("screenshot", view="top")
            await c.call("edit_component", components=["p-1"], action="hide")
            assert "hidden" in await c.fails("selection", action="pick", points=[[200, 350]])
            await c.call("screenshot", view="top")
            assert (await pick((500, 350)))["picks"][0]["component"] == "p-2"  # now it fills the picture
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_a_picture_cut_open(tmp_path: Path):
    """section shows the inside for one picture; the view, the model and its unsaved-changes flag are as before."""

    async def body(c: Session):
        await block(c, 100, 60, 20)
        try:
            await outline(c, "face@0,20,0", {"type": "circle", "center": [0, 0], "radius": 10})
            await c.call("extrude", cut=True, depth=10)
            await c.call("save_document", path="p.sldprt")
            _, images = await c.call("screenshot", view="front")
            whole = picture(images)
            volume = (await c.call("mass_properties"))["volume_mm3"]
            meta, images = await c.call("screenshot", view="front", section="plane:Front")
            cut = picture(images)
            assert meta["section"] == {"plane": "plane:Front", "offset": 0}
            changed = lambda x, y: max(abs(a - b) for a, b in zip(cut.getpixel((x, y)), whole.getpixel((x, y)))) > 12
            px = cut.width * 0.88 / 100  # the 100 mm wide block fills the picture but for its margins
            x, y = cut.width / 2, cut.height / 2
            across = [cut.getpixel((round(x + d * px), round(y - 5 * px))) for d in (-20, 0, 20)]  # material, pocket, material
            assert across[0] == across[2] != across[1] and changed(round(x), round(y - 5 * px)) and not changed(round(x), round(y + 5 * px))  # in the pocket, and below it
            assert "out of date" not in (said := await c.fails("selection", action="pick", points=[[500, 350]])) and "cut open" in said
            assert "from -30 to 30 mm" in await c.fails("screenshot", view="front", section="plane:Front", section_offset=50)
            # the pocket is 20 wide in its middle, 12 wide 8 off it and gone 15 off; with the other side kept it shows from behind
            for view, offset, flip, half in (("front", 8, False, 6), ("front", -8, False, 6), ("front", 15, False, 0), ("front", 0, True, 0), ("back", 0, True, 10)):
                _, images = await c.call("screenshot", view=view, section="plane:Front", section_offset=offset, section_flip=flip)
                deep = picture(images)
                row = [deep.getpixel((i, round(y - 5 * px))) for i in range(round(x - 15 * px), round(x + 15 * px))]
                assert sum(p != row[0] for p in row) / px == pytest.approx(2 * half, abs=1), (view, offset, flip)
            _, images = await c.call("screenshot", view="front")
            assert picture(images).tobytes() == whole.tobytes()
            assert (await c.call("mass_properties"))["volume_mm3"] == volume
            assert not next(d for d in (await c.call("sw_info"))["documents"] if d["title"].lower().startswith("p")).get("unsaved_changes")
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_the_cut_of_a_picture_lies_where_it_was_asked_for(tmp_path: Path):
    """A pocket at one end only: a plane, a face and the plane of a turned component count along their own normals, and an
    exploded assembly is cut where it is shown."""

    async def body(c: Session):
        await block(c, 100, 60, 20)
        await c.call("start_sketch", on="face@40,20,0")
        await c.call("sketch", entities=[{"type": "circle", "center": [0, 20, 15], "radius": 10}], coords="model")
        await c.call("finish_sketch")
        await c.call("extrude", cut=True, depth=10)
        await c.call("save_document", path="p.sldprt")

        async def pocket(view: str, up: float, ref: str, offset: float, flip: bool = False) -> bool:
            """Whether the pocket shows on the row `up` mm above the middle of the picture."""
            _, images = await c.call("screenshot", view=view, section=ref, section_offset=offset, section_flip=flip)
            im = picture(images)
            px = im.width * 0.88 / 100
            row = [im.getpixel((i, round(im.height / 2 - up * px))) for i in range(round(im.width / 2 - 20 * px), round(im.width / 2 + 20 * px))]
            return len(set(row)) > 1

        for view, up, ref, there, gone, flip in (
                ("front", 5, "plane:Front", 15, -15, False), ("back", 5, "plane:Front", 15, -15, True), ("top", -15, "face@40,20,0", -5, -15, False),
                ("bottom", 15, "face@40,20,0", -5, -15, True), ("bottom", 15, "face@40,0,0", -15, -5, False)):
            assert [await pocket(view, up, ref, at, flip) for at in (there, gone)] == [True, False], (view, ref, flip)
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="p.sldprt", position=[0, 0, 0], rotation=[0, 180, 0])
            assert [await pocket("back", 5, "plane:p-1/Front", at) for at in (15, -15)] == [True, False]
            assert [await pocket("front", 5, "plane:Front", at) for at in (-15, 15)] == [True, False]
            await c.call("insert_component", path="p.sldprt", position=[0, 20, 0])
            assert "from 0 to 40 mm" in await c.fails("screenshot", section="plane:Top", section_offset=90)
            await c.call("exploded_view", steps=[{"components": ["p-2"], "direction": "y", "distance": 60}])
            assert "from 0 to 20 mm, 80 to 100 mm" in await c.fails("screenshot", section="plane:Top", section_offset=30)
            assert [await pocket("top", -15, "plane:Top", at) for at in (95, 85)] == [True, False]
        finally:
            await c.call("close_document", save=False)
            await c.call("close_document", save=False)

    run(tmp_path, body)
