"""Live tests of imports that are not sound, against files whose faults are known: written by step_files.py, or by SolidWorks with a
face taken out afterwards."""

import math
import re
from pathlib import Path

import pytest
import step_files as sf
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()

BLOCK, BORE = 40 * 30 * 20, math.pi * 25 * 20


def holed(top: bool = True, bore: bool = True, wide: float = 5.0) -> dict:
    """The block with a hole of radius 5 through its middle."""
    faces = sf.box(40, 30, 20, leave_out=() if top else ("top",))
    faces["bottom"].holes = [((20.0, 15.0, 0.0), 5.0)]
    if top:
        faces["top"].holes = [((20.0, 15.0, 20.0), wide)]
    if bore:
        faces["bore"] = sf.Bore((20.0, 15.0, 0.0), 5.0, 20.0)
    return faces


SHAFT = math.pi * (100 * 38 + 2 * (100 + 90 + 81) / 3)


def shaft(*leave_out: str) -> dict:
    """A shaft of diameter 20 and length 40 with chamfers of 1 mm."""
    faces = {"low": sf.Disc((0.0, 0.0, 0.0), 9.0, False), "low chamfer": sf.Bore((0.0, 0.0, 0.0), 9.0, 1.0, 10.0, boss=True), "wall": sf.Bore((0.0, 0.0, 1.0), 10.0, 39.0, boss=True),
             "high chamfer": sf.Bore((0.0, 0.0, 39.0), 10.0, 40.0, 9.0, boss=True), "high": sf.Disc((0.0, 0.0, 40.0), 9.0, True)}
    return {n: f for n, f in faces.items() if n not in leave_out}


def sunk(both: bool = False) -> dict:
    """The block with a hole of radius 5 that has a countersink 2 deep, or one at either end, whose cones are missing."""
    faces = holed(wide=7.0)
    if both:
        faces["bottom"].holes = [((20.0, 15.0, 0.0), 7.0)]
    faces["bore"] = sf.Bore((20.0, 15.0, 2.0 if both else 0.0), 5.0, 18.0)
    return faces


def two_blocks() -> dict:
    """Two blocks above each other with a hole each, whose walls are missing."""
    low, high = holed(bore=False), holed(bore=False)
    for f in high.values():
        f.corners = [(x, y, z + 25) for x, y, z in f.corners]
        f.at, f.holes = f.corners[0], [((x, y, z + 25), r) for (x, y, z), r in f.holes]
    return low | {f"high {n}": f for n, f in high.items()}


def cover() -> dict:
    """A round cover of diameter 200, 5 thick, with six holes of diameter 3.4 on a circle of 190: 3.3 mm from its edge, and its top missing."""
    at = [(95 * math.cos(math.radians(60 * k)), 95 * math.sin(math.radians(60 * k)), 0.0) for k in range(6)]
    faces = {"bottom": sf.Disc((0.0, 0.0, 0.0), 100.0, False, holes=[(p, 1.7) for p in at]), "rim": sf.Bore((0.0, 0.0, 0.0), 100.0, 5.0, boss=True)}
    return faces | {f"bore {k}": sf.Bore(p, 1.7, 5.0) for k, p in enumerate(at)}


UP, DOWN, NECK = (0.0, 0.0, 1.0), (0.0, 0.0, -1.0), 20 - math.sqrt(84)
STUD = math.pi * (16 * NECK + 4000 / 3 - (10 - math.sqrt(84)) ** 2 * (20 + math.sqrt(84)) / 3)


def ball(radius: float, middle: float, turn: float, neck: float = 0.0) -> dict:
    """The face of a ball on the z axis in two pieces, `piece` of so many degrees and `rest`, whose lowest points are cut off at a neck."""
    low = middle - math.sqrt(radius ** 2 - neck ** 2)
    ways = [(math.cos(math.radians(t)), math.sin(math.radians(t)), 0.0) for t in (0, turn)]
    centre, top = (0.0, 0.0, middle), (0.0, 0.0, middle + radius)
    foot = [(neck * x, neck * y, low) for x, y, _ in ways]
    up = [(foot[k], top, centre, (y, -x, 0.0)) for k, (x, y, _) in enumerate(ways)]
    down = [(top, foot[k], centre, (-y, x, 0.0)) for k, (x, y, _) in enumerate(ways)]
    round_it = [[(foot[k], foot[1 - k], (0.0, 0.0, low), UP)] if neck else [] for k in (0, 1)]
    return {name: sf.Skin("ball", centre, UP, [*round_it[k], up[1 - k], down[k]], radius) for k, name in enumerate(("piece", "rest"))}


def stud(turn: float, *leave_out: str) -> dict:
    """A ball of diameter 20 on a neck of diameter 8, both in two pieces, the first of so many degrees; its middle is 20 above the foot."""
    low, high = ([(4 * math.cos(math.radians(t)), 4 * math.sin(math.radians(t)), z) for t in (0, turn)] for z in (0.0, NECK))
    at = [(0.0, 0.0, z) for z in (0.0, NECK)]
    faces = {"foot": sf.Skin("plane", at[0], DOWN, [(low[1], low[0], at[0], DOWN), (low[0], low[1], at[0], DOWN)])} | ball(10.0, 20.0, turn, neck=4.0)
    for k, m in ((0, 1), (1, 0)):
        faces[f"neck {k}"] = sf.Skin("cylinder", at[0], UP, [(low[k], low[m], at[0], UP), (low[m], high[m]), (high[m], high[k], at[1], DOWN), (high[k], low[k])], 4.0)
    return {n: f for n, f in faces.items() if n not in leave_out}


def quartered() -> dict:
    """A ball of radius 10 with a quarter cut out, of which only the two flat sides of the cut are there."""
    top, foot, middle = (0.0, 0.0, 10.0), (0.0, 0.0, -10.0), (0.0, 0.0, 0.0)
    return {"along x": sf.Skin("plane", middle, (0.0, 1.0, 0.0), [(foot, top), (top, foot, middle, (0.0, 1.0, 0.0))]),
            "along y": sf.Skin("plane", middle, (1.0, 0.0, 0.0), [(top, foot), (foot, top, middle, (1.0, 0.0, 0.0))])}


def notched() -> dict:
    """The block with a half-round pocket of radius 5, 8 deep, open to its front, whose wall and floor are missing."""
    faces = sf.box(40, 30, 20, leave_out=("top", "front"))
    front = [(0.0, 0.0, 0.0), (40.0, 0.0, 0.0), (40.0, 0.0, 20.0), (25.0, 0.0, 20.0), (25.0, 0.0, 12.0), (15.0, 0.0, 12.0), (15.0, 0.0, 20.0), (0.0, 0.0, 20.0)]
    top = [(0.0, 0.0, 20.0), (15.0, 0.0, 20.0), (25.0, 0.0, 20.0), (40.0, 0.0, 20.0), (40.0, 30.0, 20.0), (0.0, 30.0, 20.0)]
    edges = [(a, b) if k != 1 else (a, b, (20.0, 0.0, 20.0), DOWN) for k, (a, b) in enumerate(zip(top, top[1:] + top[:1]))]
    return faces | {"front": sf.Face(front, (0, -1, 0)), "top": sf.Skin("plane", top[0], UP, edges)}


def taper() -> dict:
    """A shaft that tapers from diameter 20 to 16 over a length of 20, with a keyway across 40 degrees whose walls and floor are missing."""
    turn = [math.radians(t) for t in (160, 200)]
    (a, b), (c, d) = ([(r * math.cos(t), r * math.sin(t), z) for t in turn] for r, z in ((9.5, 5.0), (8.5, 15.0)))
    mouth = [(a, c), (c, d, (0.0, 0.0, 15.0), UP), (d, b), (b, a, (0.0, 0.0, 5.0), DOWN)]
    return {"low": sf.Disc((0.0, 0.0, 0.0), 10.0, False), "wall": sf.Bore((0.0, 0.0, 0.0), 10.0, 20.0, 8.0, boss=True, mouth=mouth), "high": sf.Disc((0.0, 0.0, 20.0), 8.0, True)}


def drum() -> dict:
    """A disc of diameter 400, 10 thick, with a hole of 2 x 2 in its wall, of which only the mouth is there."""
    turn = (1.5, 1.5 + 2 / 200)
    (a, b), (c, d) = ([(200 * math.cos(t), 200 * math.sin(t), z) for t in turn] for z in (4.0, 6.0))
    mouth = [(a, c), (c, d, (0.0, 0.0, 6.0), UP), (d, b), (b, a, (0.0, 0.0, 4.0), DOWN)]
    return {"low": sf.Disc((0.0, 0.0, 0.0), 200.0, False), "wall": sf.Bore((0.0, 0.0, 0.0), 200.0, 10.0, boss=True, mouth=mouth), "high": sf.Disc((0.0, 0.0, 10.0), 200.0, True)}


def splined() -> dict:
    """A shaft of diameter 20 and length 20 whose wall is a B-spline over 40 degrees, with the mouth of a keyway in that."""
    on = lambda t, z: (10 * math.cos(math.radians(t)), 10 * math.sin(math.radians(t)), z)  # noqa: E731
    foot, top = (0.0, 0.0, 0.0), (0.0, 0.0, 20.0)
    low, high = ([on(t, z) for t in (0, 40)] for z in (0.0, 20.0))
    (a, b), (c, d) = ([on(t, z) for t in (10, 30)] for z in (5.0, 15.0))
    mouth = [(a, c), (c, d, (0.0, 0.0, 15.0), UP), (d, b), (b, a, (0.0, 0.0, 5.0), DOWN)]
    return {"low": sf.Skin("plane", foot, DOWN, [(low[1], low[0], foot, DOWN), (low[0], low[1], foot, DOWN)]), "high": sf.Skin("plane", top, UP, [(high[0], high[1], top, UP), (high[1], high[0], top, UP)]),
            "keyed": sf.rolled(foot, top, *low, mouth), "rest": sf.Skin("cylinder", foot, UP, [(low[1], low[0], foot, UP), (low[0], high[0]), (high[0], high[1], top, DOWN), (high[1], low[1])], 10.0)}


def rounded() -> dict:
    """The block with roundings of radius 4 along the three edges at one corner, B-splines each, and without the ball-shaped face between them."""
    o, x, y, z = (36.0, 26.0, 16.0), (40.0, 26.0, 16.0), (36.0, 30.0, 16.0), (36.0, 26.0, 20.0)
    foot, left, front = (36.0, 26.0, 0.0), (0.0, 26.0, 16.0), (36.0, 0.0, 16.0)
    bottom = [(0.0, 0.0, 0.0), (0.0, 30.0, 0.0), (36.0, 30.0, 0.0), (40.0, 26.0, 0.0), (40.0, 0.0, 0.0)]
    up = [(0.0, 0.0, 20.0), (0.0, 26.0, 20.0), (0.0, 30.0, 16.0), (40.0, 0.0, 16.0), (36.0, 0.0, 20.0)]
    line = lambda *p: list(zip(p, p[1:]))  # noqa: E731
    return {"bottom": sf.Skin("plane", bottom[0], DOWN, [*line(*bottom[:3]), (bottom[2], bottom[3], foot, DOWN), *line(bottom[3], bottom[4], bottom[0])]),
            "top": sf.Face([up[0], up[4], z, up[1]], UP), "back": sf.Face([bottom[1], up[2], y, bottom[2]], (0, 1, 0)), "right": sf.Face([bottom[4], bottom[3], x, up[3]], (1, 0, 0)),
            "front": sf.Skin("plane", bottom[0], (0.0, -1.0, 0.0), [*line(bottom[0], bottom[4], up[3]), (up[3], up[4], front, (0.0, -1.0, 0.0)), *line(up[4], up[0], bottom[0])]),
            "left": sf.Skin("plane", bottom[0], (-1.0, 0.0, 0.0), [*line(bottom[0], up[0], up[1]), (up[1], up[2], left, (-1.0, 0.0, 0.0)), *line(up[2], bottom[1], bottom[0])]),
            "along z": sf.rolled(foot, (0.0, 0.0, 16.0), bottom[3], bottom[2]), "along x": sf.rolled(left, (36.0, 0.0, 0.0), up[2], up[1]), "along y": sf.rolled(o, (0.0, -26.0, 0.0), x, z)}


def slope() -> dict:
    """A block whose top, which is missing, slopes both ways, with a pocket 4 x 4 in it. The file gives three decimals, so that the corners
    are up to 0.0005 off the plane of the top."""
    high = lambda x, y: (x, y, round(20 + 0.1234567 * x + 0.0712345 * y, 3))  # noqa: E731
    low = lambda x, y: (x, y, 0.0)  # noqa: E731
    floor = lambda x, y: (x, y, 10.0)  # noqa: E731
    faces = {"bottom": sf.Face([low(0.0, 0.0), low(0.0, 30.0), low(40.0, 30.0), low(40.0, 0.0)], (0, 0, -1)), "floor": sf.Face([floor(11.3, 8.7), floor(15.3, 8.7), floor(15.3, 12.7), floor(11.3, 12.7)], (0, 0, 1))}
    outer, inner = [(0.0, 0.0), (40.0, 0.0), (40.0, 30.0), (0.0, 30.0)], [(11.3, 8.7), (15.3, 8.7), (15.3, 12.7), (11.3, 12.7)]
    for name, at, foot, way in (("side", outer, low, 1), ("wall", inner, floor, -1)):
        for k, (p, q) in enumerate(zip(at, at[1:] + at[:1])):
            corners, normal = [foot(*p), foot(*q), high(*q), high(*p)], (way * (q[1] - p[1]), way * (p[0] - q[0]), 0.0)
            faces[f"{name} {k}"] = sf.Face(corners[::way], normal)
    return faces


SLOPE = 40 * 30 * (20 + 0.1234567 * 20 + 0.0712345 * 15) - 4 * 4 * (10 + 0.1234567 * 13.3 + 0.0712345 * 10.7)
CORNER = BLOCK - (1 - math.pi / 4) * 16 * (36 + 26 + 16) - 64 * (1 - math.pi / 6)


def sieve() -> dict:
    """A plate 130 x 130 x 5 with 225 holes of diameter 4, whose top is missing."""
    faces, at = sf.box(130, 130, 5, leave_out=("top",)), [(9.0 + 8 * i, 9.0 + 8 * k, 0.0) for i in range(15) for k in range(15)]
    faces["bottom"].holes = [(p, 2.0) for p in at]
    return faces | {f"bore {k}": sf.Bore(p, 2.0, 5.0) for k, p in enumerate(at)}


def moved(side: str | None, change) -> dict:
    """The block with the corners of one side, or of all of them, put elsewhere."""
    faces = sf.box(40, 30, 20, own=(side,) if side else ())
    for f in [faces[side]] if side else faces.values():
        f.corners = change(f.corners)
        f.at = f.corners[0]
    return faces


class Written:
    """The faces of the one solid in a STEP file of SolidWorks, by their numbers."""

    def __init__(self, path: Path):
        self.text = path.read_text(errors="replace")
        self.lines = {n: re.sub(r"\s+", "", v) for n, v in re.findall(r"#(\d+)\s*=\s*([^;]*);", self.text)}
        self.shell = next(n for n, v in self.lines.items() if v.startswith("CLOSED_SHELL"))
        self.faces = self.refs(self.shell)

    def refs(self, n: str) -> list[str]:
        return re.findall(r"#(\d+)", self.lines[n])

    def kind(self, face: str) -> str:
        return self.lines[self.refs(face)[-1]].split("(")[0]

    def radius(self, face: str) -> float:
        """The last number of its surface: the radius of a cylinder."""
        return float(re.findall(r"\d+\.\d*(?:E[-+]?\d+)?", self.lines[self.refs(face)[-1]])[-1])

    def slant(self, face: str) -> bool:
        """Whether the plane of a face looks along none of the axes."""
        normal = self.lines[self.refs(self.refs(self.refs(face)[-1])[0])[1]]
        return max(abs(float(x)) for x in re.findall(r"-?\d+\.\d*(?:E[-+]?\d+)?", normal)) < 0.999

    def without(self, path: Path, *gone: str) -> None:
        left = ",".join(f"#{x}" for x in self.faces if x not in gone)
        path.write_text(re.sub(rf"#{self.shell}\s*=[^;]*;", f"#{self.shell}=CLOSED_SHELL('',({left}));", self.text))


async def mended(c: Session, name: str) -> dict:
    """What the repair of a file says, with the model still open."""
    out = await c.call("import_file", path=name, repair=True)
    return out["repair"]


def test_what_is_wrong_with_an_import_is_named_with_its_place(tmp_path: Path):
    """A side left out and a corner that does not meet: found by check_geometry, mended in the open part, and checked again."""
    sf.write(tmp_path / "lid.step", sf.box(40, 30, 20, leave_out=("top",)))
    sf.write(tmp_path / "corner.step", moved("top", lambda corners: [(39.98, 30.0, 20.0) if c == (40, 30, 20) else c for c in corners]))
    sf.write(tmp_path / "good.step", sf.box(40, 30, 20))

    async def body(c: Session):
        out = await c.call("import_file", path="lid.step")
        assert (out["solid_bodies"], out["surface_bodies"]) == (0, 1) and "import_file(repair=true)" in out["hint"]
        try:
            out = await c.call("check_geometry")
            (sheet,) = out["surfaces"]
            (gap,) = sheet["openings"]
            assert not out["ok"] and "repair=true" in out["hint"] and sheet["faults"] == 0 and (gap["center"], gap["size_mm"]) == ([20, 15, 20], [40, 30, 0])
            assert sorted(gap["edges"]) == ["edge@0,15,20", "edge@20,0,20", "edge@20,30,20", "edge@40,15,20"]
            out = (await c.call("import_file", repair=True))["repair"]
            assert out["repaired"] and (out["before"]["openings"], out["after"]["openings"], out["after"]["solid_bodies"]) == (1, 0, 1) and "left" not in out
            assert out["after"]["volume_mm3"] == pytest.approx(BLOCK) and out["after"]["size_mm"] == [40, 30, 20] and out["after"]["faces"] == 6
            assert [(x["with"], x["sure"], x["center"]) for x in out["closed"]] == [("a flat face", True, [20, 15, 20])]
            out = await c.call("check_geometry")
            assert out["ok"] and not {"surfaces", "gaps", "hint"} & set(out)
        finally:
            await c.call("close_document")
        await c.call("import_file", path="lid.step")
        try:  # a boss on it is a solid, but does not make the import one
            await c.call("start_sketch", on="face@40,15,10")
            await c.call("sketch", entities=[{"type": "circle", "center": [40, 15, 10], "radius": 3}], coords="model")
            await c.call("finish_sketch")
            await c.call("extrude", depth=5)
            assert not (await c.call("check_geometry"))["ok"]
            out = (await c.call("import_file", repair=True))["repair"]
            assert out["after"]["volume_mm3"] == pytest.approx(BLOCK + math.pi * 9 * 5) and [x["sure"] for x in out["closed"]] == [True] and "note" not in out  # its link stays
        finally:
            await c.call("close_document")
        await c.call("import_file", path="corner.step")
        try:
            out = await c.call("check_geometry")
            assert out["ok"] and out["gaps"][0]["gap_mm"] == pytest.approx(0.02, abs=1e-3) and "0.02 mm apart" in out["hint"]  # SolidWorks takes it for sound
            out = (await c.call("import_file", repair=True))["repair"]
            assert out["after"]["volume_mm3"] == pytest.approx(BLOCK) and out["after"]["widest_gap_mm"] == 0 and "gaps" not in await c.call("check_geometry")
        finally:
            await c.call("close_document")
        out = await mended(c, "good.step")  # keeps its link to the file
        try:
            assert not out["repaired"] and "Nothing is wrong" in out["note"] and "MBimport" in {f["type"] for f in (await c.call("list_features"))["features"]}
            await c.call("surface", kind="offset", faces=["face@20,15,20"], distance=5)  # a surface of one's own is no fault of the import
            out = await c.call("check_geometry")
            assert out["ok"] and "hint" not in out and len(out["surfaces"]) == 1 and "Nothing is wrong" in (await c.call("import_file", repair=True))["repair"]["note"]
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_missing_faces_are_made_again(tmp_path: Path):
    """Each of these comes in as open surfaces; the volume tells whether the right faces were put in."""
    bow = moved("top", lambda corners: [corners[k] for k in (0, 2, 1, 3)])
    cases = {  # name: (faces of the file, whether it claims to be closed, volume, faces of the closings that are sure)
        "bore": (holed(bore=False), True, BLOCK - BORE, ["a cylinder of diameter 10 mm"]),
        "holed_lid": (holed(top=False), True, BLOCK - BORE, ["a flat face with a hole in it"]),
        "two_sides": (sf.box(40, 30, 20, leave_out=("top", "right")), True, BLOCK, ["a flat face", "a flat face"]),
        "loose_sheets": (sf.box(40, 30, 20, leave_out=("top",)), False, BLOCK, ["a flat face"]),
        "crossed_outline": (bow, True, BLOCK, None),
        "sieve": (sieve(), True, 130 * 130 * 5 - 225 * math.pi * 4 * 5, ["a flat face with 225 holes in it"]),
        "two_blocks": (two_blocks(), True, 2 * (BLOCK - BORE), ["a cylinder of diameter 10 mm"] * 2),
        "cover": (cover(), True, math.pi * 5 * (100 ** 2 - 6 * 1.7 ** 2), ["a flat face with 6 holes in it"]),
        "ball_stud": (stud(180, "piece"), True, STUD, ["a ball-shaped face of radius 10 mm"]),
        "most_of_a_ball": (stud(90, "rest"), True, STUD, ["a ball-shaped face of radius 10 mm"]),  # the larger of the two pieces that its edges bound
        "corner_of_a_ball": (rounded(), True, CORNER, ["a ball-shaped face of radius 4 mm"]),  # its edges are free-form curves, and so are the faces beside them
        "slope": (slope(), True, SLOPE, ["a flat face with a hole in it"]),
        # whole round walls: not to be closed with a lid at either end
        "shaft_wall": (shaft("wall"), True, SHAFT, []),
        "shaft_chamfers": (shaft("low chamfer", "high chamfer"), True, SHAFT, []),
        "shaft_end": (shaft("low"), True, SHAFT, []),
        "countersink": (sunk(), True, BLOCK - math.pi * (25 * 18 + 2 * (49 + 35 + 25) / 3), []),
        "countersinks": (sunk(both=True), True, BLOCK - math.pi * (25 * 16 + 4 * (49 + 35 + 25) / 3), []),
    }
    for name, (faces, closed, *_) in cases.items():
        sf.write(tmp_path / f"{name}.step", faces, closed)

    async def body(c: Session):
        for name, (_, _, volume, closings) in cases.items():
            out = await mended(c, f"{name}.step")
            try:
                # the edges of a skin that came in pieces are 0.001 mm loose: on its thousands of mm2 that can make some mm3. The volume of a ball is worked out to 0.01 mm3,
                # and of the corner between free-form roundings SolidWorks tells 0.21 less than its faces enclose. What it guesses there by itself is 3.4 less
                off = 1 if out["before"]["surface_bodies"] > 1 else 0.5 if name == "corner_of_a_ball" else 0.05 if "ball" in name else 0.01
                assert out["repaired"] and out["after"]["volume_mm3"] == pytest.approx(volume, abs=off), (name, out)
                assert (out["after"]["solid_bodies"], out["after"]["surface_bodies"], out["after"]["faults"]) == (2 if name == "two_blocks" else 1, 0, 0) and "left" not in out, (name, out)
                if closings is not None:
                    assert [x["with"] for x in out["closed"] if x["sure"]] == closings, (name, out)
                assert (await c.call("check_geometry"))["ok"], name
                if name == "corner_of_a_ball":
                    assert [(f["center"], f["radius"]) for f in (await c.call("list_faces", type="sphere"))["faces"]] == [([36.0, 26.0, 16.0], 4.0)]
            finally:
                await c.call("close_document")

    run(tmp_path, body)


def test_closings_that_may_be_wrong_are_not_sure(tmp_path: Path):
    """A pocket open to the front, a keyway in a taper and one in a B-spline, a small hole in a drum, whose walls and floors are missing:
    closed flush, since the faces round them are whole. And a ball with a quarter cut out, whose two flat sides are the sides of a quarter as well."""
    cases = {"notched": (notched(), BLOCK, ["a flat face", "a flat face"]), "taper": (taper(), math.pi * 20 * (100 + 80 + 64) / 3, ["a cone"]), "quartered": (quartered(), None, ["a ball-shaped face of radius 10 mm"]),
             "splined": (splined(), math.pi * 100 * 20, ["a cylinder of diameter 20 mm"]), "drum": (drum(), math.pi * 200 ** 2 * 10, ["a flat face"])}
    for name, (faces, *_) in cases.items():
        sf.write(tmp_path / f"{name}.step", faces)

    async def body(c: Session):
        for name, (_, volume, closings) in cases.items():
            out = await mended(c, f"{name}.step")
            try:
                assert out["repaired"] and [(x["with"], x["sure"]) for x in out["closed"]] == [(x, False) for x in closings] and "compare them with the supplier's drawing" in out["note"], (name, out)
                assert volume is None or out["after"]["volume_mm3"] == pytest.approx(volume, abs=0.01), (name, out)
            finally:
                await c.call("close_document")

    run(tmp_path, body)


def test_a_bore_with_a_cross_hole_and_half_a_rounding(tmp_path: Path):
    """A block with a bore of radius 5, a hole of radius 2 from its side into that, and a boss with a rounding of 2 at its foot. The rim of the
    cross hole is a curve that SolidWorks only comes near, while the circles at the ends of the bore are exact."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "rectangle", "corner1": [0, 0], "corner2": [40, 30]}])
            await c.call("finish_sketch")
            await c.call("extrude", depth=20)
            for on, center, r, how in (("face@35,25,20", [25, 15, 20], 5, {"cut": True, "end": "through_all"}), ("face@40,5,5", [40, 15, 10], 2, {"cut": True, "depth": 15}),
                                       ("face@35,25,20", [9, 15, 20], 4, {"depth": 6})):
                await c.call("start_sketch", on=on)
                await c.call("sketch", entities=[{"type": "circle", "center": center, "radius": r}], coords="model")
                await c.call("finish_sketch")
                await c.call("extrude", **how)
            await c.call("fillet", radius=2, edges=["edge@13,15,20"])
            await c.call("export", path="whole.step", step_ap="214")
        finally:
            await c.call("close_document")
        turn = [math.pi * ((k + 0.5) / 200 - 0.5) for k in range(200)]
        cross = math.pi * 4 * 15 - sum(8 * math.cos(t) ** 2 * math.sqrt(25 - 4 * math.sin(t) ** 2) for t in turn) * math.pi / 200  # up to the bore, whose wall is less than 15 away
        foot = 2 * math.pi * (4 * 4 * (1 - math.pi / 4) + 8 * (5 / 6 - math.pi / 4))
        volume = BLOCK - BORE - cross + math.pi * 16 * 6 + foot
        whole = Written(tmp_path / "whole.step")
        bore = [n for n in whole.faces if whole.kind(n) == "CYLINDRICAL_SURFACE" and abs(whole.radius(n) - 5) < 0.001]
        for gone, closing in ((bore, "a cylinder of diameter 10 mm"), ([n for n in whole.faces if whole.kind(n) == "TOROIDAL_SURFACE"][:1], "a rounding of radius 2 mm")):
            whole.without(tmp_path / "part.step", *gone)
            out = await mended(c, "part.step")
            try:
                assert gone and out["repaired"] and [(x["with"], x["sure"]) for x in out["closed"]] == [(closing, True)], out
                assert (out["after"]["solid_bodies"], out["after"]["openings"], out["after"]["faults"]) == (1, 0, 0) and out["after"]["volume_mm3"] == pytest.approx(volume, abs=1), out
            finally:
                await c.call("close_document")

    run(tmp_path, body)


def test_faces_taken_out_of_a_part_that_solidworks_wrote(tmp_path: Path):
    """Half a bore, half a rounded edge, the face with a boss and a pocket on it: each taken out of the file and put back by the repair.
    The same with a face of an IGES file."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Front")
            await c.call("sketch", entities=[{"type": "center_rectangle", "center": [0, 0], "size": [60, 40]}])
            await c.call("finish_sketch")
            await c.call("extrude", depth=20)
            await c.call("fillet", radius=6, edges=["edge@30,20,10", "edge@-30,20,10", "edge@30,-20,10", "edge@-30,-20,10"])
            for x, y, r, how in ((-15, 0, 5, {"cut": True, "end": "through_all"}), (5, 0, 4, {"cut": True, "depth": 10}), (20, 5, 5, {"depth": 8})):
                await c.call("start_sketch", on="face@-2,-15,20")
                await c.call("sketch", entities=[{"type": "circle", "center": [x, y, 20], "radius": r}], coords="model")
                await c.call("finish_sketch")
                await c.call("extrude", **how)
            await c.call("export", path="whole.step", step_ap="214")
            await c.call("export", path="whole.igs")
        finally:
            await c.call("close_document")
        volume = (2400 - 36 * (4 - math.pi)) * 20 + math.pi * (-25 * 20 - 16 * 10 + 25 * 8)
        whole = Written(tmp_path / "whole.step")
        front = max((n for n in whole.faces if whole.kind(n) == "PLANE"), key=lambda n: len(whole.refs(n)))  # with the rims of the hole, the pocket and the boss
        for n in [front, *(n for n in whole.faces if whole.kind(n) == "CYLINDRICAL_SURFACE")]:
            whole.without(tmp_path / "part.step", n)
            out = await mended(c, "part.step")
            try:
                assert out["repaired"] and out["after"]["volume_mm3"] == pytest.approx(volume, abs=1) and all(x["sure"] for x in out["closed"]), (whole.lines[n], out)
            finally:
                await c.call("close_document")
        rows = (tmp_path / "whole.igs").read_text(errors="replace").splitlines()
        first = next(k for k, row in enumerate(rows) if row[72:73] == "D" and row[:8].strip() == "144")  # a trimmed surface
        for k in (first, first + 1):  # its entry takes two lines; type 0 is an entity to pass over
            rows[k] = "       0" + rows[k][8:]
        (tmp_path / "part.igs").write_text("\n".join(rows) + "\n")
        out = await mended(c, "part.igs")
        try:
            assert (out["before"]["surface_bodies"], out["before"]["openings"]) == (1, 1) and out["after"]["volume_mm3"] == pytest.approx(volume, abs=1), out
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_a_shaft_in_pieces_with_a_slanted_end(tmp_path: Path):
    """A shaft of diameter 20 that ends at a slant, 37.5 high on its axis, without that end and without its chamfer of 1 mm. The ellipse is a
    curve that SolidWorks only comes near when it reads the file."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            for on, shape, how in (("plane:Top", {"type": "circle", "center": [0, 0], "radius": 10}, {"depth": 60}),
                                   ("plane:Front", {"type": "polyline", "points": [[-20, 30], [20, 45], [20, 80], [-20, 80]], "closed": True}, {"cut": True, "end": "through_all_both"})):
                await c.call("start_sketch", on=on)
                await c.call("sketch", entities=[shape])
                await c.call("finish_sketch")
                await c.call("extrude", **how)
            await c.call("chamfer", distance=1, edges=["edge@10,0,0"])
            await c.call("export", path="slant.step", step_ap="214")
        finally:
            await c.call("close_document")
        whole = Written(tmp_path / "slant.step")
        whole.without(tmp_path / "pieces.step", *(n for n in whole.faces if whole.kind(n) == "CONICAL_SURFACE" or whole.kind(n) == "PLANE" and whole.slant(n)))
        out = await mended(c, "pieces.step")
        try:
            volume = math.pi * (100 * 36.5 + (100 + 90 + 81) / 3)
            assert out["before"]["surface_bodies"] == 2 and out["repaired"] and out["after"]["volume_mm3"] == pytest.approx(volume, abs=1) and "left" not in out, out
            assert sorted((x["with"], x["sure"]) for x in out["closed"]) == [("a cone", False), ("a flat face", True)]
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_what_cannot_be_mended_is_said(tmp_path: Path):
    """A side 0.3 mm away from its neighbours, a face that is there twice, and a part with features of one's own."""
    sf.write(tmp_path / "high.step", moved("top", lambda corners: [(x, y, 20.3) for x, y, _ in corners]))
    twice = sf.box(40, 30, 20)
    sf.write(tmp_path / "twice.step", twice | {"again": twice["top"]})

    async def body(c: Session):
        out = await mended(c, "high.step")
        try:
            assert not out["repaired"] and out["before"] == out["after"] and "Nothing could be mended" in out["note"]
            assert "gaps of up to 0.3 mm" in " ".join(out["left"]) and "replace" in out["note"]
        finally:
            await c.call("close_document")
        out = await mended(c, "twice.step")
        try:
            assert "loose flat face of 1200 mm2" in out["left"][0] and out["after"]["volume_mm3"] == pytest.approx(BLOCK)
        finally:
            await c.call("close_document")
        await c.call("new_document", kind="part")
        try:
            assert "this part has none" in await c.fails("import_file", repair=True)
        finally:
            await c.call("close_document")

    run(tmp_path, body)
