"""Dash-number tables kept in .xlsx and .csv files, against a real SolidWorks."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run

from solidworks_mcp import tables
from solidworks_mcp.tables import parse_header

pytestmark = pytest.mark.integration
needs_solidworks()


def write(path: Path, rows: dict[str, dict], unit: str = "mm") -> None:
    """A table file of {configuration: {header: value}}."""
    headers = {h: parse_header(h) for cells in rows.values() for h in cells}
    tables.write_table(path, "test", unit, list(headers.values()), {n: {headers[h]: v for h, v in cells.items()} for n, cells in rows.items()})


def read(path: Path) -> dict[str, dict]:
    return {n: {c.header: v for c, v in cells.items()} for n, cells in tables.read_table(path).rows.items()}


async def disc(c: Session) -> tuple[str, str]:
    """A disc of 20 mm, 5 mm thick, with a hole of 6 mm: the names of its thickness and of the hole."""
    await c.call("new_document", kind="part")
    await c.call("start_sketch", on="plane:Top")
    await c.call("sketch", entities=[{"type": "circle", "center": [0, 0], "diameter": 20}])
    await c.call("finish_sketch")
    boss = (await c.call("extrude", depth=5))["feature"]
    await c.call("start_sketch", on="face@8,5,0")
    await c.call("sketch", entities=[{"type": "circle", "center": [0, 0], "diameter": 6}])
    await c.call("finish_sketch")
    return f"D1@{boss}", (await c.call("extrude", cut=True, end="through_all"))["feature"]


def test_family_kept_in_a_workbook(tmp_path: Path):
    """Compared, applied, changed at one place, written back and read again; part numbers and a material last over a reopening."""
    f = tmp_path / "BRK-1001.xlsx"

    async def body(c: Session):
        depth, hole = await disc(c)
        solid, bored = math.pi * 100, math.pi * (100 - 9)
        volume = {"-001": solid * 10, "-002": bored * 12.5, "-002A": bored * 12.5}
        family = {"-002A": {"$PARENT": "-002", "$PARTNUMBER": "$C"},
                  "-001": {depth: 10, f"$STATE@{hole}": "S", "$DESCRIPTION": "THIN, 2\" \u00d86", "$PRP@PartNo": "007", "$PARTNUMBER": "BRK-1001-001", "$LIBRARY:MATERIAL@test": "6061-T6 (SS)"},
                  "-002": {depth: 12.5, f"$STATE@{hole}": "U", "$PARTNUMBER": "BRK-1001-002"}}
        try:
            write(f, family)
            look = await c.call("configuration_table", from_file="BRK-1001.xlsx", compare=True)
            assert look["new_configurations"] == ["-002A", "-001", "-002"] and look["not_in_table"] == ["Default"] and look["changes"] == []
            assert [r["name"] for r in (await c.call("configurations"))["configurations"]] == ["Default"]

            out = await c.call("configuration_table", from_file="BRK-1001.xlsx")
            assert out["applied"] == 3 and out["active"] == "Default"
            assert {r["config"]: r["volume_mm3"] for r in out["rebuilt"]} == {n: pytest.approx(v, abs=0.01) for n, v in volume.items()} and not any("rebuild_errors" in r for r in out["rebuilt"])
            shown = {r["config"]: r for r in out["configurations"]}
            library = next(k for k in shown["-001"] if k.startswith("$LIBRARY"))  # with the name of the part, which has none yet
            assert shown["-001"] == {"config": "-001", "$PARENT": None, "$PARTNUMBER": "BRK-1001-001", depth: 10, f"$STATE@{hole}": "S", "$DESCRIPTION": "THIN, 2\" \u00d86",
                                     "$PRP@PartNo": "007", library: "SOLIDWORKS Materials:6061-T6 (SS)"}
            assert shown["Default"][depth] == 5 and shown["Default"][library] is None and shown["-002A"]["$PARENT"] == "-002" and shown["-002A"]["$PARTNUMBER"] == "$C"
            for name, v in volume.items():  # and as the other tools see it
                await c.call("configurations", action="activate", name=name)
                assert (await c.call("mass_properties"))["volume_mm3"] == pytest.approx(v, abs=0.01)
            await c.call("configurations", action="activate", name="Default")
            assert (await c.call("configuration_table", from_file="BRK-1001.xlsx", compare=True))["changes"] == []

            family["-002"][depth] = 12  # one value changed in the file: seen, and the model left alone until it is applied
            write(f, family)
            look = await c.call("configuration_table", from_file="BRK-1001.xlsx", compare=True)
            assert look["changes"] == [{"config": "-002", "column": depth, "model": 12.5, "file": 12.0}]
            await c.call("configurations", action="activate", name="-002")
            assert (await c.call("mass_properties"))["volume_mm3"] == pytest.approx(volume["-002"], abs=0.01)
            await c.call("configurations", action="activate", name="Default")
            out = await c.call("configuration_table", from_file="BRK-1001.xlsx")
            assert out["rebuilt"] == [{"config": "-002", "volume_mm3": pytest.approx(bored * 12, abs=0.01)}]

            # what differs, without naming columns; and a derived configuration that must not follow its parent
            shown = {r["config"]: r for r in (await c.call("configuration_table"))["configurations"]}
            assert shown["-002"][depth] == 12 and shown["-001"][f"$STATE@{hole}"] == "S" and shown["-001"]["$PRP@PartNo"] == "007"
            family["-002A"][depth] = shown["-002A"][depth]
            family["-002"][depth] = 13
            write(f, family)
            await c.call("configuration_table", from_file="BRK-1001.xlsx")
            assert [r[depth] for r in (await c.call("configuration_table", columns=[depth]))["configurations"] if r["config"] in ("-002", "-002A")] == [13, family["-002A"][depth]]
            family["-002"][depth] = family["-002A"][depth] = 12
            write(f, family)
            await c.call("configuration_table", from_file="BRK-1001.xlsx")

            # the model written to a file by itself, after it was saved, closed and opened again
            await c.call("save_document", path="disc.sldprt")
            await c.call("close_document")
            await c.call("open_document", path="disc.sldprt")
            out = await c.call("configuration_table", save_as="saved.xlsx")
            assert out["saved_columns"] == ["$DESCRIPTION", "$PARTNUMBER", "$PARENT", depth, f"$STATE@{hole}", "$PRP@PartNo", "$LIBRARY:MATERIAL@disc"]
            saved = read(tmp_path / "saved.xlsx")
            assert list(saved)[-1] == "-002A" and saved["Default"] == {"$PARTNUMBER": saved["Default"]["$PARTNUMBER"], depth: 5.0, f"$STATE@{hole}": "U"}
            assert saved["-001"] == {"$DESCRIPTION": "THIN, 2\" \u00d86", "$PARTNUMBER": "BRK-1001-001", depth: 10.0, f"$STATE@{hole}": "S", "$PRP@PartNo": "007", "$LIBRARY:MATERIAL@disc": "SOLIDWORKS Materials:6061-T6 (SS)"}
            again = await c.call("configuration_table", from_file="saved.xlsx")
            assert again["changes"] == [] and again["applied"] == 0 and again["not_in_table"] == []
            assert "already exists" in await c.fails("configuration_table", save_as="saved.xlsx")
            assert (await c.call("configuration_table", save_as="saved.xlsx", overwrite=True))["replaced"] is True

            saved["-009"] = {depth: 3.0}  # typed into the file and not applied yet
            write(tmp_path / "saved.xlsx", saved)
            assert "the row -009" in await c.fails("configuration_table", save_as="saved.xlsx", overwrite=True) and read(tmp_path / "saved.xlsx")["-009"] == {depth: 3.0}

            write(f, {"-004": {"D9@Nowhere": 1, "D1@" + hole: 2}})
            assert "no such dimension" in await c.fails("configuration_table", from_file="BRK-1001.xlsx") and len((await c.call("configurations"))["configurations"]) == 4

            # lengths in inches: the file has to say so, or the caller
            await c.call("document_settings", units="ips")
            (tmp_path / "inch.csv").write_text(f",{depth}\n-001,0.5\n")
            assert "units='in'" in await c.fails("configuration_table", from_file="inch.csv")
            out = await c.call("configuration_table", from_file="inch.csv", units="in")
            assert out["changes"] == [{"config": "-001", "column": depth, "model": 10.0, "file": 12.7}] and out["rebuilt"][0]["volume_mm3"] == pytest.approx(solid * 12.7, abs=0.01)
            out = await c.call("configuration_table", columns=[depth], save_as="out.csv")
            assert out["units"] == "in" and read(tmp_path / "out.csv")["-001"][depth] == 0.5
            await c.call("configuration_table", columns=[depth], export_csv="mm.csv")
            assert "pass units='mm'" in await c.fails("configuration_table", from_file="mm.csv")
            assert (await c.call("configuration_table", from_file="mm.csv", units="mm", compare=True))["changes"] == []
        finally:
            await c.call("close_document")

    run(tmp_path, body)


def test_assembly_table_and_part_numbers_in_a_bom(tmp_path: Path):
    """An assembly's table: a component left out of one configuration and a mate's distance; and what $PARTNUMBER is for."""

    async def body(c: Session):
        await c.call("new_document", kind="part")
        await c.call("start_sketch", on="plane:Front")
        await c.call("sketch", entities=[{"type": "rectangle", "corner1": [0, 0], "corner2": [20, 10]}])
        await c.call("finish_sketch")
        depth = f"D1@{(await c.call('extrude', depth=5))['feature']}"
        await c.call("save_document", path="blk.sldprt")
        write(tmp_path / "blk.csv", {"-001": {depth: 8, "$PARTNUMBER": "BLK-77-001"}})
        out = await c.call("configuration_table", from_file="blk.csv")
        assert out["rebuilt"] == [{"config": "-001", "volume_mm3": pytest.approx(1600)}]
        await c.call("save_document")
        await c.call("close_document")
        await c.call("new_document", kind="assembly")
        try:
            await c.call("insert_component", path="blk.sldprt", fix=True, configuration="Default")
            await c.call("insert_component", path="blk.sldprt", position=[50, 0, 0], configuration="-001")
            await c.call("add_mate", type="distance", refs=["face@blk-1/20,5,2", "face@blk-2/50,5,2"], distance=30)
            dims = [d["name"] for rows in (await c.call("dimensions"))["dimensions"].values() for d in rows if d["value"] == 30]
            gap = "@".join(dims[0].split("@")[:2])
            await c.call("save_document", path="pair.sldasm")

            out = await c.call("configuration_table", save_as="start.xlsx")  # one configuration: every dimension, to start from
            assert gap in out["saved_columns"] and depth not in out["saved_columns"]
            write(tmp_path / "pair.xlsx", {"wide": {gap: 45, "$STATE@BLK<2>": "U"}, "single": {"$STATE@BLK<2>": "Suppressed"}})  # named in other letters
            out = await c.call("configuration_table", from_file="pair.xlsx")
            assert out["new_configurations"] == ["wide", "single"] and [r["config"] for r in out["rebuilt"]] == ["wide", "single"]
            assert {r["config"]: (r[gap], r["$STATE@blk<2>"]) for r in out["configurations"]} == {"Default": (30, "U"), "wide": (45, "U"), "single": (30, "S")}
            assert (await c.call("configuration_table", from_file="pair.xlsx", compare=True))["changes"] == []
            mate = gap.split("@")[1]  # out in one of them, where nothing it ties is; and out with the component in another
            await c.call("configuration_table", rows=[{"config": "loose", "suppress": [mate]}])
            out = await c.call("configuration_table", save_as="mates.xlsx")
            assert f"$STATE@{mate}" in out["saved_columns"]
            assert {n: cells.get(f"$STATE@{mate}") for n, cells in read(tmp_path / "mates.xlsx").items()} == {"Default": "U", "wide": "U", "single": None, "loose": "S"}
            await c.call("configurations", action="delete", name="loose")
            out = await c.call("configuration_table", save_as="without.xlsx")
            assert f"$STATE@{mate}" not in out["saved_columns"] and "$STATE@blk<2>" in out["saved_columns"]
            write(tmp_path / "back.xlsx", {"single": {"$STATE@blk<2>": "U"}, "wide": {gap: 40}})
            assert [x["model"] for x in (await c.call("configuration_table", from_file="back.xlsx", compare=True))["changes"]] == ["S", 45]

            async def seen(name: str) -> tuple:
                await c.call("configurations", action="activate", name=name)
                rows = {r["name"]: r for r in (await c.call("list_components"))["components"]}
                return bool(rows["blk-2"].get("suppressed")), (await c.call("bounding_box"))["size"][0]

            assert (await seen("wide"))[1] == pytest.approx(20 + 45 + 20, abs=0.01) and (await seen("single"))[0] is True and (await seen("Default")) == (False, pytest.approx(70, abs=0.01))
            await c.call("save_document")
            d = await c.call("create_drawing", sheet="A3", isometric=False)
            bom = await c.call("drawing_table", kind="bom", view=d["views"][0]["name"], balloons=False)
            assert "BLK-77-001" in [r[1] for r in bom["rows"][1:]], bom["rows"]
            await c.call("close_document")
        finally:
            await c.call("close_document")

    run(tmp_path, body)
