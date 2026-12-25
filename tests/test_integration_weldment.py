"""Weld beads against a real SolidWorks: their lengths and masses, worked out by hand from the joints, and the weld table."""

from __future__ import annotations

from math import pi
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()


def _rect(a: list[float], b: list[float]) -> dict:
    return {"type": "rectangle", "corner1": a, "corner2": b}


async def _tee(c: Session, *, merge: bool = False, lift: float = 0.0, plate: float = 100.0) -> None:
    """A plate of 100 (or `plate`) x 60 x 10 below y = 0, and a web of 80 x 6, 30 high, that stands on it (or `lift` above it) along x."""
    await c.call("new_document", kind="part")
    for on, corner, how in (("plane:Top", [plate / 2, 30], dict(depth=10, reverse=True)), ("face@0,0,0", [40, 3], dict(depth=30, merge=merge) | ({"start_offset": lift} if lift else {}))):
        await c.call("start_sketch", on=on)
        await c.call("sketch", entities=[_rect([-corner[0], -corner[1]], corner)])
        await c.call("finish_sketch")
        await c.call("extrude", **how)


async def _names(c: Session) -> list[str]:
    return [f["name"] for f in (await c.call("list_features"))["features"]]


SIDE, BACK, END, OTHER_END, PLATE = "face@0,15,3", "face@0,15,-3", "face@40,15,0", "face@-40,15,0", "face@0,0,25"


def test_weld_beads_by_size(tmp_path: Path):
    """Three beads of 5 and two of 3 on a tee: the joint is 80 long, 6 wide and 172 all round. Stainless steel weighs 8 g/cm3."""

    async def body(c: Session):
        await _tee(c)
        try:
            tree = await _names(c)
            made = await c.call("weld_bead", size=5, faces=[SIDE], to=[PLATE])
            assert made["length_mm"] == 80 and made["welds"] == [{"size_mm": 5, "beads": 1, "length_mm": 80, "features": made["features"]}] and "no material" in made["note"]
            await c.call("feature_action", action="delete", features=made["features"])
            assert await _names(c) == tree and "no weldment cut list" in await c.fails("cut_list")

            await c.call("set_material", name="AISI 304")
            weighs = (await c.call("mass_properties"))["mass_kg"]
            made = await c.call("weld_bead", size=5, faces=[SIDE], to=[PLATE])
            assert made["welds"][0]["mass_kg"] == pytest.approx(80 * 12.5 * 8e-6, abs=1e-5)  # the flat fillet of 5: 12.5 mm2
            known = await c.call("cut_list")
            assert f"{made['features'][0]} lies along {SIDE} already" in await c.fails("weld_bead", size=4, faces=[SIDE], to=[PLATE]) and await c.call("cut_list") == known
            assert "Give the faces of one side only" in await c.fails("weld_bead", size=4, faces=[END, OTHER_END], to=[PLATE], side="both_sides") and await c.call("cut_list") == known
            await c.call("set_material", name="6061 Alloy")  # 2.7 g/cm3: the weld metal is that of the part as it is now
            assert (await c.call("cut_list"))["welds"][0]["mass_kg"] == pytest.approx(80 * 12.5 * 2.7e-6, abs=1e-5)
            await c.call("set_material", name="AISI 304")
            # 80 long in pieces of 10 with their middles 35 apart: three of them
            made = await c.call("weld_bead", size=5, faces=[BACK], to=[PLATE], intermittent=[10, 35], filler="ER308L", process="TIG 141")
            assert made["length_mm"] == 30 and made["welds"][0]["length_mm"] == 110 and made["welds"][0]["mass_kg"] == pytest.approx(110 * 12.5 * 8e-6, abs=1e-5)
            assert (made["welds"][0]["filler"], made["welds"][0]["process"]) == ("ER308L", "TIG 141")
            # the two ends do not hang together, so each has a bead of its own; the throat is given
            made = await c.call("weld_bead", size=3, faces=[END, OTHER_END], to=[PLATE], section=6)
            assert len(made["features"]) == 2 and made["length_mm"] == 12
            listed = await c.call("cut_list", save_as="tee.csv")
            welds = listed["welds"]
            assert [(w["size_mm"], w["beads"], w["length_mm"]) for w in welds] == [(3, 2, 12), (5, 2, 110)]
            assert [Path(p).name for p in listed["saved"]][-1] == "tee_welds.csv" and (tmp_path / "tee_welds.csv").read_text(encoding="utf-8-sig").splitlines()[1:] == [
                "3,2,12,6,0.00058,,", "5,2,110,12.5,0.011,ER308L,TIG 141"]
            assert welds[0]["mass_kg"] == pytest.approx(12 * 6 * 8e-6, abs=1e-5)
            assert (await c.call("mass_properties"))["mass_kg"] == pytest.approx(weighs)  # a bead has no material of its own

            await c.call("save_document", path="tee.sldprt")
            await c.call("close_document")
            await c.call("open_document", path="tee.sldprt")
            assert (await c.call("cut_list"))["welds"] == welds
            view = (await c.call("create_drawing", sheet="A3", isometric=False))["views"][0]["name"]
            try:
                table = await c.call("drawing_table", kind="weld", view=view)
                assert table["rows"][0] == ["ITEM NO.", "WELD SIZE", "SYMBOL", "WELD LENGTH", "WELD MATERIAL", "QTY."]
                # the broken one: three pieces of 10 with gaps of 25, 30 in all
                assert [[row[k] for k in (1, 3, 4, 5)] for row in table["rows"][1:]] == [["5", "80", "ER308L", "1"], ["5", "3X10(25){30}", "ER308L", "1"], ["3", "6", "", "2"]]
            finally:
                await c.call("close_document", save=False)
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_parts_of_a_joint_and_what_is_refused(tmp_path: Path):
    async def body(c: Session):
        async def bead(**how) -> float:
            """The length of a bead on the side of the web, which is taken out again."""
            made = await c.call("weld_bead", **dict(size=5, faces=[SIDE], to=[PLATE]) | how)
            await c.call("feature_action", action="delete", features=made["features"])
            return made["length_mm"]

        await _tee(c)
        try:
            tree = await _names(c)
            for how, long in ((dict(side="both_sides"), 160), (dict(side="all_around"), 172), (dict(faces=[SIDE, END]), 86), (dict(length=30, start=10), 30),
                              (dict(length=30, start=10, from_other_end=True), 30), (dict(length=30, side="both_sides"), 60), (dict(side="both_sides", intermittent=[20, 40], staggered=True), 80),
                              (dict(faces=None, to=None, edges=["edge@0,0,3"]), 80), (dict(faces=None, to=None, edges=["edge@0,0,3", "edge@40,0,0"]), 86)):
                assert await bead(**how) == long, how
            for how, said in ((dict(length=90), "joint is 80 mm long"), (dict(length=30, start=60), "does not fit 60 mm from its end"), (dict(faces=[SIDE], to=[BACK]), "both on"),
                              (dict(intermittent=[20, 20]), "longer than the piece"), (dict(section=12), "no material yet")):
                assert said in await c.fails("weld_bead", **dict(size=5, faces=[SIDE], to=[PLATE]) | how), how
            assert await _names(c) == tree
            # the two ends of one side leave room for each other, and not for a bead over all of it
            for start in (0, 60):
                assert (await c.call("weld_bead", size=5, faces=[SIDE], to=[PLATE], length=20, start=start))["length_mm"] == 20
            assert "or along a part of it" in await c.fails("weld_bead", size=5, faces=[SIDE], to=[PLATE])
        finally:
            await c.call("close_document", save=False)
        for how, said in ((dict(merge=True), "both on"), (dict(lift=6), "6 mm away")):
            await _tee(c, **how)
            try:
                assert said in await c.fails("weld_bead", size=5, faces=["face@0,15,3"], to=[PLATE])
                if "merge" in how:  # one body: along the edges of the joint
                    assert (await c.call("weld_bead", size=5, edges=["edge@0,0,3"]))["length_mm"] == 80
            finally:
                await c.call("close_document", save=False)

    run(tmp_path, body)


def test_beads_in_a_part_that_changes(tmp_path: Path):
    """Two beads of 3 mm, 4 and 20 long, whose section was given as 6 mm2, through another metal and other units; steel weighs 8 g/cm3 and aluminium 2.7."""

    async def body(c: Session):
        await _tee(c)
        try:
            await c.call("document_settings", units="mks")  # where lengths are shown to a centimetre, and 4 mm is 0.00
            await c.call("set_material", name="AISI 304")
            for start, length in ((0, 4), (60, 20)):
                made = await c.call("weld_bead", size=3, faces=[SIDE], to=[PLATE], start=start, length=length, section=6)
            row = {"size_mm": 3, "beads": 2, "length_mm": 24, "section_mm2": 6}
            assert made["welds"][0] == row | {"mass_kg": 0.00115, "features": made["welds"][0]["features"]}  # 24 x 6 x 8e-6
            for tool, how, mass in (("set_material", {"name": "6061 Alloy"}, 0.00039), ("document_settings", {"units": "ips"}, 0.00039), ("document_settings", {"units": "mmgs"}, 0.00039), ("set_material", {"name": "AISI 304"}, 0.00115)):
                await c.call(tool, **how)
                assert (await c.call("cut_list"))["welds"][0] == row | {"mass_kg": mass, "features": made["welds"][0]["features"]}, how
            # what the bead lay on is rounded off: the list and the next bead do without it
            await c.call("weld_bead", size=5, edges=["edge@0,0,30"])
            await c.call("fillet", edges=["edge@0,0,30"], radius=3)
            assert (await c.call("weld_bead", size=4, faces=[BACK], to=[PLATE]))["length_mm"] == 80
            assert {w["size_mm"]: w["length_mm"] for w in (await c.call("cut_list"))["welds"] if w["size_mm"] < 5} == {3: 24, 4: 80}
        finally:
            await c.call("close_document", save=False)
        await _tee(c, plate=60)  # the web stands out over both ends of it
        try:
            tree = await _names(c)
            assert "all of its outline on the other one" in await c.fails("weld_bead", size=5, faces=[SIDE], to=[PLATE], side="all_around")
            assert await _names(c) == tree and (await c.call("weld_bead", size=5, faces=[SIDE], to=[PLATE], side="both_sides"))["length_mm"] == 120
            await c.call("save_document", path="over.sldprt")
            view = (await c.call("create_drawing", sheet="A3", isometric=False))["views"][0]["name"]
            try:  # a row for each side, with the length of both in each
                table = await c.call("drawing_table", kind="weld", view=view)
                assert [(row[3], row[5]) for row in table["rows"][1:]] == [("120", "1")] * 2 and "count one of them" in table["note"]
            finally:
                await c.call("close_document", save=False)
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_a_given_section_outlives_what_happens_to_the_part(tmp_path: Path):
    """A bead of 3 mm and 6 mm2 whose web is suppressed while the part becomes aluminium and inches; a section that weighs 1 kg to the
    metre, the number SolidWorks starts with; and the table of a broken weld on both sides, whose two rows both count."""

    async def body(c: Session):
        await _tee(c)
        try:
            await c.call("document_settings", units="mmgs")
            await c.call("set_material", name="AISI 304")
            bead = (await c.call("weld_bead", size=3, faces=[SIDE], to=[PLATE], section=6))["features"][0]
            web = next(f["name"] for f in reversed((await c.call("list_features"))["features"]) if "Extrude" in f["name"])
            await c.call("feature_action", action="suppress", features=[web])
            assert next(f for f in (await c.call("list_features"))["features"] if f["name"] == bead).get("suppressed")
            await c.call("set_material", name="6061 Alloy")
            await c.call("document_settings", units="ips")
            await c.call("feature_action", action="unsuppress", features=[web, bead])
            row = (await c.call("cut_list"))["welds"][0]
            assert (row["section_mm2"], row["mass_kg"]) == (6, 0.0013) and "note" not in row  # 80 x 6 x 2.7e-6
            await c.call("document_settings", units="mmgs")
            await c.call("set_material", name="AISI 304")
            heavy = await c.call("weld_bead", size=6, faces=[END], to=[PLATE], section=125)
            assert {w["size_mm"]: (w["section_mm2"], w["mass_kg"]) for w in heavy["welds"]} == {3: (6, 0.00384), 6: (125, 0.006)}
            await c.call("weld_bead", size=5, faces=[BACK], to=[PLATE], length=20, filler="ER308L")
        finally:
            await c.call("close_document", save=False)
        await _tee(c)
        try:
            await c.call("set_material", name="AISI 304")
            assert (await c.call("weld_bead", size=5, faces=[SIDE], to=[PLATE], side="both_sides", intermittent=[20, 40]))["length_mm"] == 80
            await c.call("save_document", path="broken.sldprt")
            view = (await c.call("create_drawing", sheet="A3", isometric=False))["views"][0]["name"]
            try:
                table = await c.call("drawing_table", kind="weld", view=view)
                assert [row[3] for row in table["rows"][1:]] == ["2X20(20){40}"] * 2 and "both count" in table["note"]
            finally:
                await c.call("close_document", save=False)
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_beads_of_a_frame_in_inches(tmp_path: Path):
    """A round tube on a square one: 40 across, so its bead is 40 pi long all round. The part measures in inches and pounds."""

    async def body(c: Session):
        await c.call("new_document", kind="part", units="ips")
        try:
            for line, shape, size in (([[-100, 0], [100, 0]], "square_tube", [50, 3]), ([[0, 25], [0, 125]], "round_tube", [40, 2])):
                await c.call("start_sketch", on="plane:Front")
                await c.call("sketch", entities=[{"type": "line", "from": line[0], "to": line[1]}])
                await c.call("finish_sketch")
                await c.call("structural_member", shape=shape, size=size)
            await c.call("set_material", name="AISI 304")
            made = await c.call("weld_bead", size=2, faces=["face@0,75,20"], to=["face@80,25,0"])
            assert made["length_mm"] == pytest.approx(40 * pi, abs=0.01) and made["welds"][0]["mass_kg"] == pytest.approx(40 * pi * 2 * 8e-6, rel=1e-3)
            out = await c.call("cut_list")
            assert out["members"] == 2 and out["welds"] == made["welds"]
            await c.call("feature_action", action="delete", features=made["features"])
            made = await c.call("weld_bead", size=3, faces=["face@0,75,20"], to=["face@80,25,0"], length=50)
            assert made["length_mm"] == pytest.approx(50, abs=0.01)
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_a_bead_that_one_configuration_goes_without(tmp_path: Path):
    """The feature list names the beads and says which is suppressed; a table of the configurations holds the difference and brings it back."""

    async def body(c: Session):
        await _tee(c)
        try:
            await c.call("set_material", name="AISI 304")
            near, far = [(await c.call("weld_bead", size=size, faces=[face], to=[PLATE]))["features"][0] for size, face in ((5, SIDE), (3, BACK))]
            listed = {f["name"]: f for f in (await c.call("list_features"))["features"]}
            assert {near, far} <= set(listed) and not listed[near].get("suppressed") and not listed[far].get("suppressed")
            await c.call("configuration_table", rows=[{"config": "-002"}])
            await c.call("feature_action", action="suppress", features=[far], configurations=["-002"])
            await c.call("configuration_table", save_as="family.csv")
            table = (tmp_path / "family.csv").read_text(encoding="utf-8-sig")
            assert f"$STATE@{far}" in table and near not in table
            await c.call("configurations", action="activate", name="-002")
            listed = {f["name"]: f for f in (await c.call("list_features"))["features"]}
            assert listed[far].get("suppressed") and not listed[near].get("suppressed")
            await c.call("feature_action", action="unsuppress", features=[far], configurations=["-002"])
            assert (await c.call("configuration_table", from_file="family.csv", compare=True))["changes"]
            await c.call("configuration_table", from_file="family.csv")
            listed = {f["name"]: f for f in (await c.call("list_features"))["features"]}
            assert listed[far].get("suppressed") and not listed[near].get("suppressed")
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)


def test_a_bead_that_lost_its_joint_is_named(tmp_path: Path):
    async def body(c: Session):
        await _tee(c)
        try:
            await c.call("set_material", name="AISI 304")
            kept, lost = (await c.call("weld_bead", size=5, faces=[SIDE], to=[PLATE]))["features"][0], (await c.call("weld_bead", size=3, edges=["edge@-40,15,3"]))["features"][0]
            assert (await c.call("rebuild"))["ok"]
            await c.call("fillet", edges=["edge@-40,15,3"], radius=2)  # the edge it was laid along is gone
            out = await c.call("rebuild")
            assert out["ok"] is False and lost in str(out) and kept not in str(out)
            await c.call("edit_sketch", sketch=next(n for n in await _names(c) if n.startswith("Sketch")))
            assert list((await c.call("finish_sketch"))["rebuild_errors"]) == [lost]
        finally:
            await c.call("close_document", save=False)

    run(tmp_path, body)
