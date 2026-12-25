"""The runtime with a real SolidWorks: switching documents, references, and what the audit log says about it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from live import Session, needs_solidworks, run

pytestmark = pytest.mark.integration
needs_solidworks()


async def _block(c: Session, size: float) -> None:
    await c.call("new_document", kind="part")
    await c.call("start_sketch", on="plane:Top")
    await c.call("sketch", entities=[{"type": "rectangle", "corner1": [0, 0], "corner2": [size, 20]}])
    await c.call("finish_sketch")
    await c.call("extrude", depth=10)


def test_switching_documents_and_vertex_references(tmp_path: Path):
    async def body(c: Session):
        opened = []
        try:
            await _block(c, 30)
            opened.append((await c.call("save_document", path="one.sldprt"))["saved"])
            await _block(c, 50)
            title = (await c.call("sw_info"))["active"]["title"]  # not saved yet: known by its title
            opened.append(title)
            assert (await c.call("activate_document", name="one.sldprt"))["path"] == opened[0]
            assert (await c.call("mass_properties"))["volume_mm3"] == pytest.approx(30 * 20 * 10)
            assert (await c.call("activate_document", name=title))["title"] == title
            assert (await c.call("mass_properties"))["volume_mm3"] == pytest.approx(50 * 20 * 10)

            m = await c.call("measure", refs=["vertex@0,0,0", "vertex@50,10,0"])
            assert m["distance_mm"] == pytest.approx((50**2 + 10**2) ** 0.5, abs=1e-3)
            assert "nearest vertex" in await c.fails("measure", refs=["vertex@25,0,0", "vertex@50,10,0"])
            assert "expected edge@x,y,z" in await c.fails("measure", refs=["edge@25,0", "vertex@50,10,0"])
        finally:
            for name in reversed(opened):
                await c.call("close_document", name=name)

    run(tmp_path, body)
    from solidworks_mcp import audit

    log = tmp_path / "audit" / "audit.jsonl"
    assert audit.verify(log)[0]
    records = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    switch = next(r for r in records if r["tool"] == "activate_document")
    assert switch["document"] != switch["document_after"] and switch["document_after"].endswith("one.SLDPRT")
    assert "document_after" not in next(r for r in records if r["tool"] == "mass_properties")


def test_every_listed_point_names_its_own_face(tmp_path: Path):
    async def body(c: Session):
        await c.call("new_document", kind="part")
        try:
            await c.call("start_sketch", on="plane:Top")
            await c.call("sketch", entities=[{"type": "center_rectangle", "center": [0, 0], "size": [60, 60]},
                                             {"type": "circle", "center": [0, 0], "radius": 10}])
            await c.call("finish_sketch")
            await c.call("extrude", depth=10)
            await c.call("fillet", edges=["edge@30,5,30"], radius=5)
            await c.call("fillet", edges=["edge@10,10,0"], radius=2)
            faces = (await c.call("list_faces"))["faces"]
            assert len(faces) == 9  # 4 sides, top, bottom, bore, and the two fillets
            for f in faces:  # the nearest point to the middle of the top lies on the bore, where two faces meet
                got = await c.call("measure", refs=["face@" + ",".join(map(str, f["point"]))])
                assert got["area_mm2"] == pytest.approx(f["area_mm2"], rel=1e-4), f
            assert "where 2 faces meet" in await c.fails("measure", refs=["face@30,10,0"])
        finally:
            await c.call("close_document")

    run(tmp_path, body)
