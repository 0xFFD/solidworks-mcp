"""Releases of an assembly with its parts, and where a file is used, without SolidWorks (the stand-ins of test_doc.py)."""

import json
import os
import types
import zipfile
import zlib
from pathlib import Path

import pytest
import test_doc
from test_doc import Doc, Properties, component

from solidworks_mcp import pmi, relink, tools_doc, tools_features, tools_inspect, tools_release, whereused
from solidworks_mcp.errors import SwError

sw = test_doc.sw  # the fixture

# ------------------------------------------------------------------------------------------ revisions


@pytest.mark.parametrize("rev, following", [
    ("-", "A"), ("A", "B"), ("H", "J"), ("N", "P"), ("P", "R"), ("R", "T"), ("W", "Y"), ("Y", "AA"), ("Z", "AA"), ("S", "T"), ("AA", "AB"), ("AY", "BA"),
    ("YY", "AAA"), ("1", "2"), ("01", "02"), ("09", "10"), ("99", "100"), ("P1", "P2"), ("A1", "A2"), ("A9", "A10"), ("1A", "1B"), ("--", None), ("A-", None),
    ("99999999", None), ("YYYYYYYY", None)])
def test_the_revision_that_would_follow(rev, following):
    assert tools_release._next_rev(rev) == following
    if following:
        assert tools_release._rev_key(following) > tools_release._rev_key(rev)


def test_the_first_revision_of_the_same_scheme():
    assert [tools_release._first_rev(r) for r in ("B", "-", "3", "02", "P4", "1A")] == ["A", "A", "1", "01", "P1", "A"]


# ------------------------------------------------------------------------------------------ an assembly with its parts


@pytest.fixture
def kit(sw, monkeypatch):
    """top uses sub, pin and block; sub uses pin. The pin has a drawing."""
    parts = {n: Doc(sw.ws / f"{n}.{'sldasm' if n in ('top', 'sub') else 'sldprt'}", 2 if n in ("top", "sub") else 1, PartNo=no, visible=n == "top")
             for n, no in (("top", "A-1"), ("sub", "S-1"), ("pin", "P-1"), ("block", "P-2"))}
    k = types.SimpleNamespace(**parts, drawing=Doc(sw.ws / "pin.slddrw", 3), closed=[], order=[], flat=None, fail=set(), errors={}, log=sw.ws / "releases" / "release_log.csv", ws=sw.ws)
    k.drawing.views = [("Sheet1", k.pin, "Default")]
    for d in (k.top, k.sub, k.pin, k.block):
        d.levels["Default"] = Properties()
    for doc, used in ((k.pin, ()), (k.block, ()), (k.sub, (k.pin,)), (k.top, (k.sub, k.pin, k.block)), (k.drawing, (k.pin,))):
        Path(doc.path).write_text("\n".join([doc.title, *(u.path for u in used)]))
    k.sub.components = [component("pin-1", k.pin)]
    k.top.components = [component("block-1", k.block), component("pin-1", k.pin), component("sub-1", k.sub), component("sub-1/pin-1", k.pin)]
    sw.docs = [k.top, k.sub, k.pin, k.block, k.drawing]
    sw.active = lambda kind=None: k.top
    sw.app.CloseDoc = lambda path: k.closed.append(Path(path).name)

    def export(path, step_ap="auto", mesh=None):
        if Path(path).name in k.fail:
            raise SwError("Export blocked: no licence.")
        k.order.append(Path(path).name)
        Path(path).write_text("issued")
        return {"file": path}

    def flat(model):
        if model is not k.flat:
            raise SwError("A flat_dxf export needs a sheet metal part.")

    monkeypatch.setattr(tools_release, "_check_flat", flat)
    monkeypatch.setattr(tools_release, "_add_revision_row", lambda *a: "added")
    monkeypatch.setattr(tools_release, "_rebuild_errors", lambda d, rebuild=True: k.errors.get(Path(d.path).name, []))
    monkeypatch.setattr(tools_release, "export", export)
    k.release = lambda rev="A", given=None, **kw: tools_release.release(rev, "FIRST", "QA", exports=kw.pop("exports", ["step"]), components="release", component_revisions=given, **kw)
    k.logged = lambda: list(dict.fromkeys((r["part_no"], r["revision"]) for r in tools_release._log_rows(k.log)))
    return k


ALL = {"P-1": "A", "P-2": "A", "S-1": "A"}


def _files(ws):
    return {p: p.read_bytes() for p in ws.rglob("*") if p.is_file()}


def test_the_plan_of_an_assembly_asks_for_revisions_and_touches_nothing(kit):
    before = _files(kit.ws)
    out = kit.release("B", dry_run=True, exports=["step", "pdf"])
    assert out["ready"] is False and out["suggested_revisions"] == ALL
    assert [(s["file"], s["state"], s["exports"]) for s in out["plan"]] == [
        ("pin.sldprt", "not released", ["step", "pdf"]), ("block.sldprt", "not released", ["step"]), ("sub.sldasm", "not released", ["step"])]
    assert out["plan"][0]["drawing"] == "pin.slddrw" and "revision" not in out["plan"][0]
    assert "pin.sldprt (P-1): it is not released; give its revision in component_revisions ('A' would be next), or name it in standard_parts" in out["problems"][0]
    assert any("pdf and dxf are made from the drawing" in p for p in out["problems"])  # the assembly has none
    assert not any("Not every component" in p for p in out["problems"])  # they are about to be
    kit.flat = kit.block  # a sheet metal part gets its blank
    ready = kit.release("B", ALL, dry_run=True)
    assert ready["plan"][1]["exports"] == ["step", "flat_dxf"]
    assert ready["ready"] and ready["problems"] == [] and "suggested_revisions" not in ready and [s["revision"] for s in ready["plan"]] == ["A"] * 3
    assert _files(kit.ws) == before and not kit.log.exists() and all(d.saves == 0 for d in (kit.top, kit.sub, kit.pin, kit.block))
    with pytest.raises(SwError, match="Nothing was released, because 3 things stand in the way: pin.sldprt"):
        kit.release("B")
    assert _files(kit.ws) == before
    # what had no window has none again
    assert {"pin.sldprt", "block.sldprt", "sub.sldasm"} <= set(kit.closed) and "top.sldasm" not in kit.closed


def test_parts_are_released_before_what_they_go_into(kit):
    done = kit.release("B", ALL)
    assert kit.logged() == [("P-1", "A"), ("P-2", "A"), ("S-1", "A"), ("A-1", "B")]
    assert kit.order == ["P-1_A.step", "P-2_A.step", "S-1_A.step", "A-1_B.step"]
    assert [(r["part_no"], r["revision"]) for r in done["released"]] == [("P-1", "A"), ("P-2", "A"), ("S-1", "A")] and done["revision"] == "B" and "skipped" not in done
    assert done["components"] == {"block.sldprt": "P-2 A", "pin.sldprt": "P-1 A", "sub.sldasm": "S-1 A"}
    assert "pin.slddrw" in done["released"][0]["files"] and "block.slddrw" not in done["released"][1]["files"]
    manifest = json.loads((Path(done["released"][2]["folder"]) / "manifest.json").read_text(encoding="utf-8"))
    assert [(c["part_no"], c["revision"], c["state"]) for c in manifest["components"]] == [("P-1", "A", "as released")]
    # nothing changed: only the assembly gets a new revision, and a changed part is found with its next one
    again = kit.release("C")
    assert "released" not in again or again["released"] == []
    assert again["skipped"] == {"block.sldprt": "P-2 A", "pin.sldprt": "P-1 A", "sub.sldasm": "S-1 A"} and kit.logged()[4:] == [("A-1", "C")]
    kit.pin.Save3()
    plan = kit.release("D", dry_run=True)
    assert plan["suggested_revisions"] == {"P-1": "B"} and "changed since its release A; give its revision in component_revisions ('B' would be next)" in plan["problems"][0]
    done = kit.release("D", {"pin.sldprt": "b"})
    assert kit.logged()[5:] == [("P-1", "B"), ("A-1", "D")]
    assert any("S-1 A was issued with P-1 A (now B), so its issued files show the older part" in w for w in done["warnings"])
    done = kit.release("E", {"S-1": "B"})  # on demand, although its own file is unchanged
    assert kit.logged()[7:] == [("S-1", "B"), ("A-1", "E")] and "warnings" not in done


def test_a_drawing_that_changed_is_a_reason_for_a_release(kit):
    kit.release("A", ALL, exports=["step", "pdf"], dry_run=True)
    kit.release("A", ALL)
    kit.drawing.Save3()
    plan = kit.release("B", dry_run=True)
    assert plan["suggested_revisions"] == {"P-1": "B"} and plan["plan"][0]["state"] == "its drawing changed since its release"


def test_what_was_released_stays_when_the_next_one_fails(kit):
    kit.fail = {"S-1_A.step"}
    with pytest.raises(SwError) as e:
        kit.release("A", ALL)
    said = str(e.value)
    assert said.startswith("sub.sldasm (S-1 A) was not released: Export blocked: no licence.") and "they stay released: P-1 A, P-2 A" in said and "Nothing was released" not in said
    assert kit.logged() == [("P-1", "A"), ("P-2", "A")] and not (kit.ws / "releases" / "S-1" / "A").exists()
    kit.fail = {"A-1_A.step"}
    with pytest.raises(SwError, match="The assembly top.sldasm was not released: .*stay released: S-1 A"):
        kit.release("A", {"S-1": "A"})
    kit.fail = set()
    done = kit.release("A")
    assert kit.logged() == [("P-1", "A"), ("P-2", "A"), ("S-1", "A"), ("A-1", "A")] and done["skipped"]["sub.sldasm"] == "S-1 A"


def test_everything_is_checked_before_the_first_release(kit):
    kit.errors = {"sub.sldasm": ["Mate3"]}
    kit.block.read_only = True
    with pytest.raises(SwError, match=r"because 2 things stand.*block.sldprt \(P-2\): .*read-only.*sub.sldasm \(S-1\): .*Mate3"):
        kit.release("A", ALL)
    kit.errors, kit.block.read_only = {"top.sldasm": ["Mate1"]}, False
    with pytest.raises(SwError, match="because 1 thing stands.*Mate1"):
        kit.release("A", ALL)
    assert not kit.log.exists()
    kit.errors = {}
    for given, said in (({"P-9": "A"}, "component_revisions names P-9, which top.sldasm does not use. It uses P-1, P-2, S-1"), ({"P-1": "A.1"}, "P-1: 'A.1'")):
        with pytest.raises(SwError, match=said):
            kit.release("A", given)
    kit.release("B", ALL | {"P-1": "C"})
    kit.pin.Save3()
    for rev, said in (("C", "revision C is already released"), ("B", "revision B does not come after its last release C")):
        assert [said in p for p in kit.release("C", {"P-1": rev}, dry_run=True)["problems"]] == [True]


def test_bought_in_parts_and_shared_numbers(kit):
    out = kit.release("A", {"P-1": "A", "S-1": "A"}, standard_parts=["BLOCK*"])
    assert out["skipped"] == {"block.sldprt": "standard part"} and out["components"]["block.sldprt"] == "standard part"
    manifest = json.loads((Path(out["folder"]) / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["components"][0]["state"] == "standard part" and len(manifest["components"][0]["sha256"]) == 64
    with pytest.raises(SwError, match="block.sldprt .* is not released"):
        tools_release.release("B", "x", "QA", exports=["step"], components="check")
    assert tools_release.release("B", "x", "QA", exports=["step"], components="check", standard_parts=["p-2"])["components"]["block.sldprt"] == "standard part"
    kit.block.levels[""].rows["PartNo"] = (30, "P-1")
    kit.block.Save3()
    said = kit.release("C", {"P-1": "B"}, dry_run=True)["problems"]
    assert any("its part number P-1 is that of pin.sldprt as well" in p for p in said)


def test_what_is_kept_inside_the_assembly(kit):
    inside = types.SimpleNamespace(Name2="KIT^top-1", GetModelDoc2=lambda: None, GetPathName=lambda: "C:\\Temp\\KIT^top.sldasm", IsVirtual=True, ReferencedConfiguration="", GetSuppression2=lambda: 2,
                                   IsHidden=lambda _: False)
    clip = types.SimpleNamespace(**(vars(inside) | {"Name2": "sub-1/clip^sub-1", "GetPathName": lambda: "C:\\Temp\\clip^sub.sldprt"}))
    kit.top.components += [inside, clip]
    out = kit.release("A", ALL, dry_run=True)
    assert out["problems"] == ["The sub-assembly KIT is kept inside top, so it cannot be released. Save it to its own file first with subassembly(action='save_out', name='KIT')."]
    assert any(w.startswith("clip is kept inside sub and goes out with it") for w in out["warnings"])


def test_the_drawing_of_a_part_has_to_show_it(kit):
    (kit.ws / "block.slddrw").write_text(kit.pin.path)
    out = kit.release("A", ALL, dry_run=True)
    assert "drawing" not in out["plan"][1] and any("block.slddrw beside it does not show it and is left out" in w for w in out["warnings"])
    (kit.ws / "block.slddrw").unlink()
    (kit.ws / "p-2.slddrw").write_text(kit.block.path)  # by its part number
    assert tools_release._drawing_beside(kit.block.path, "P-2")[0].name.lower() == "p-2.slddrw"


def test_a_plan_leaves_the_mark_of_unsaved_changes(kit):
    """It goes with the window that a component gets for a moment, and the next release asks for it."""
    def close(path):
        next(d for d in (kit.sub, kit.pin, kit.block, kit.drawing) if d.path == path).changed = False

    tools_release.SW.app.CloseDoc = close
    kit.pin.changed = True
    out = kit.release("A", ALL, dry_run=True)
    assert kit.pin.changed and not kit.block.changed and any("unsaved changes of pin.sldprt" in w for w in out["warnings"])


def test_options_that_do_not_go_together(kit, sw):
    ask = lambda **kw: tools_release.release("A", "x", "QA", exports=[], **kw)
    with pytest.raises(SwError, match="component_revisions goes with"):
        ask(component_revisions={"P-1": "A"})
    with pytest.raises(SwError, match="standard_parts goes with"):
        ask(standard_parts=["*"], components="pack")
    sw.active = lambda kind=None: kit.pin
    sw.docs = [kit.pin]
    with pytest.raises(SwError, match="pin.sldprt is a part"):
        ask(components="release")


# ------------------------------------------------------------------------------------------ where a file is used


def _tree(folder: Path, **used):
    """Files that list the files they use, and a reader for them that counts."""
    files = {n: folder / n.replace("_", ".") for n in used}
    for n, uses in used.items():
        files[n].write_text(" ".join(uses))
    read = []

    def reader(p):
        read.append(p.name)
        names = p.read_text().split()
        return None if names == ["?"] else whereused.References(tuple(folder / n.replace("_", ".") for n in names))

    return files, reader, read


def test_the_lists_of_references_turned_round(tmp_path: Path):
    files, reader, read = _tree(tmp_path, pin_sldprt=[], sub_sldasm=["pin_sldprt"], top_sldasm=["sub_sldasm", "pin_sldprt"], big_sldasm=["top_sldasm"],
                                pin_slddrw=["pin_sldprt"], half_sldprt=["pin_sldprt"], other_sldasm=["half_sldprt"], odd_sldasm=["?"])
    (tmp_path / "~$top.sldasm").write_text("")
    (tmp_path / "releases").mkdir()
    (tmp_path / "releases" / "top.sldasm").write_text("pin_sldprt")
    found = whereused.find([tmp_path, tmp_path], skip=[tmp_path / "releases"])
    assert [p.suffix for p in found] == [".sldasm"] * 5 + [".slddrw"] + [".sldprt"] * 2
    cache: whereused.Cache = {}
    known, left = whereused.read(found, reader, cache, set(), 100)
    assert left == 0 and known[files["odd_sldasm"]] is None
    rows = [(r["file"].name, r["kind"], r["direct"], r.get("via")) for r in whereused.users(files["pin_sldprt"], known)]
    assert rows == [("sub.sldasm", "assembly", True, None), ("top.sldasm", "assembly", True, ["sub.sldasm"]), ("pin.slddrw", "drawing", True, None), ("half.sldprt", "part", True, None),
                    ("big.sldasm", "assembly", False, ["top.sldasm"]), ("other.sldasm", "assembly", False, ["half.sldprt"])]
    assert whereused.users(files["big_sldasm"], known) == []
    # only what changed is read again, and what is open every time
    read.clear()
    files["sub_sldasm"].write_text("half_sldprt half_sldprt")
    os.utime(files["sub_sldasm"], (1, 1))
    known, _ = whereused.read(found, reader, cache, {whereused.key(files["top_sldasm"])}, 100)
    assert read == ["sub.sldasm", "top.sldasm"] and not any(r["file"].name == "sub.sldasm" and r["direct"] for r in whereused.users(files["pin_sldprt"], known))
    # so many in a call, and the next call goes on
    cache.clear()
    assert [whereused.read(found, reader, cache, set(), 3)[1] for _ in range(3)] == [5, 2, 0]


def test_references_in_a_circle_and_moved_folders(tmp_path: Path):
    files, reader, _ = _tree(tmp_path, a_sldprt=["b_sldprt"], b_sldprt=["a_sldprt"])
    known, _ = whereused.read(whereused.find([tmp_path]), reader, {}, set(), 100)
    assert [r["file"].name for r in whereused.users(files["a_sldprt"], known)] == ["b.sldprt"]
    top = tmp_path / "top.sldasm"
    known = {top: whereused.References((tmp_path / "old place" / "a.sldprt",))}  # the folder was moved: SolidWorks takes the one beside it
    assert whereused.users(files["a_sldprt"], known) == [{"file": top, "kind": "assembly", "direct": True, "by_name": True}]
    known = {top: whereused.References((), (files["a_sldprt"],), ("KIT",))}
    assert whereused.users(files["a_sldprt"], known) == [{"file": top, "kind": "assembly", "direct": False, "via": ["KIT (kept inside top.sldasm)"]}]


def test_where_a_part_is_used(kit, sw, monkeypatch):
    monkeypatch.setattr(tools_release, "_REFERENCES", {})
    sw.docs = []
    ask = lambda what: tools_release.release_status(where_used=what)
    out = ask("pin.sldprt")
    assert out["file"] == "pin.sldprt" and out["scanned"] == 5 and out["released_in"] == [] and len(out["notes"]) == 1 and "Only files in the allowed folders" in out["notes"][0]
    assert [(r["file"], r["direct"], r.get("via")) for r in out["used_in"]] == [("sub.sldasm", True, None), ("top.sldasm", True, ["sub.sldasm"]), ("pin.slddrw", True, None)]
    assert ask("block")["used_in"][0]["file"] == "top.sldasm" and ask(kit.pin.path)["used_in"] == out["used_in"]
    with pytest.raises(SwError, match="No file for 'P-1' was found"):  # nothing is open and nothing released
        ask("P-1")
    sw.docs = [kit.top, kit.sub, kit.pin, kit.block, kit.drawing]
    assert ask("P-1")["used_in"] == out["used_in"]
    with pytest.raises(SwError, match="goes alone"):
        tools_release.release_status("P-1", where_used="P-1")
    (kit.ws / "old").mkdir()
    (kit.ws / "old" / "pin.sldprt").write_text("")
    with pytest.raises(SwError, match="means several files"):
        ask("pin.sldprt")


def test_released_assemblies_that_hold_a_part(kit, sw, monkeypatch):
    monkeypatch.setattr(tools_release, "_REFERENCES", {})
    kit.release("A", ALL)
    kit.release("B")
    kit.pin.Save3()
    kit.release("C", {"P-1": "B"})
    held = tools_release.release_status(where_used="P-1")
    assert held["file"] == "pin.sldprt" and not any("releases" in r["file"] for r in held["used_in"])
    assert held["released_in"] == [{"part_no": "S-1", "revision": "A", "holds": "P-1 A", "now_at": "B"},
                                   {"part_no": "A-1", "revision": "C", "holds": "P-1 B", "earlier": ["A", "B"]}]
    tools_release.release("D", "x", "QA", exports=["step"])  # does not say what it is made of
    held = tools_release.release_status(where_used="P-1")
    assert held["released_in"][1]["last_release"] == "D" and held["released_without_component_list"] == ["A-1 D"]


def test_sub_assemblies_kept_inside_are_named(kit, sw, monkeypatch):
    """SolidWorks lists KIT^top.sldasm, but not what it uses: that is no answer 'not used'."""
    monkeypatch.setattr(tools_release, "_REFERENCES", {})
    sw.docs = []
    Path(kit.top.path).write_text("C:\\Temp\\KIT^top.sldasm")
    (kit.ws / "empty.sldasm").write_text("")
    out = tools_release.release_status(where_used="block.sldprt")
    assert out["used_in"] == [] and out["not_looked_into"] == {"top.sldasm": ["KIT"]} and out["without_references"] == ["empty.sldasm"]
    assert any("Open the assembly" in n for n in out["notes"])
    # an open assembly has a tree to look in
    kit.top.components = [types.SimpleNamespace(**(vars(component("KIT^top-1", None, path="C:\\Temp\\KIT^top.sldasm")) | {"IsVirtual": True})), component("KIT^top-1/block-1", kit.block)]
    sw.docs = [kit.top]
    out = tools_release.release_status(where_used="block.sldprt")
    assert out["used_in"] == [{"file": "top.sldasm", "kind": "assembly", "direct": False, "via": ["KIT (kept inside top.sldasm)"]}] and "not_looked_into" not in out


# ------------------------------------------------------------------------------------------ tolerances in files


def _edrawings(path: Path, *categories: int, entry="Data/eModel", size=2000) -> Path:
    """An eDrawings file as SolidWorks writes it: a zip archive with a zlib stream behind the header of the model."""
    text = b";; shape " * (size // 9) + b"".join(b"(annotdimcategory=%d)" % c for c in categories)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", "x" * 5000)
        z.writestr(entry, b";; HSF V20.90 ".ljust(48) + zlib.compress(text))
    return path


def test_annotations_in_an_edrawings_file(tmp_path: Path):
    look = lambda *a, **kw: pmi.in_edrawings(_edrawings(tmp_path / "x.eprt", *a, **kw))
    assert look(3, 3) is True and look(2, 2) is False and look() is False  # 2: a dimension of a feature
    assert look(3, entry="other") is None  # another layout: no answer, not a no
    (tmp_path / "bad.eprt").write_text("no archive")
    assert pmi.in_edrawings(tmp_path / "bad.eprt") is None and pmi.in_edrawings(tmp_path / "none.eprt") is None


def test_annotations_in_a_step_file():
    assert pmi.in_step("#12=DATUM_FEATURE('A','',#3,.T.);") and pmi.in_step("#1=TESSELLATED_ANNOTATION_OCCURRENCE('',(),#2);")
    assert not pmi.in_step("#1=MANIFOLD_SOLID_BREP('BOSS_DATUM_FEATURES',#2);#2=PRESENTATION_STYLE_ASSIGNMENT((#3));")


def _annotation(kind: int, name: str):
    return types.SimpleNamespace(GetType=lambda: kind, GetName=lambda: name)


@pytest.fixture
def annotated(sw, monkeypatch):
    """A part with a datum, a frame and a dimension of its own beside those of its features."""
    monkeypatch.setattr(pmi, "SW", sw)
    for i, k in enumerate(("swDatumTag", "swDatumTargetSym", "swDisplayDimension", "swGTol", "swSFSymbol", "swWeldSymbol")):
        setattr(sw.C, k, i + 2 if i < 4 else i + 3)
    part = Doc(sw.ws / "brk.sldprt")
    part.GetAnnotations = lambda: [_annotation(2, "DetailItem1"), _annotation(5, "DetailItem2"), _annotation(4, "D1"), _annotation(4, "D12"), _annotation(4, "TXD1"), _annotation(6, "note")]
    return part


def test_a_step_file_without_the_tolerances_of_its_model_is_told(sw, annotated, tmp_path: Path):
    said = pmi.left_out(annotated, "AP214")
    assert said.startswith("The datums, tolerances and other annotations of brk.sldprt (3) are not in this file") and "AP214" in said and "(.eprt)" in said
    plain, top = Doc(sw.ws / "pin.sldprt"), Doc(sw.ws / "top.sldasm", 2)
    plain.GetAnnotations = top.GetAnnotations = lambda: None
    top.components = [component("brk-1", annotated), component("brk-2", annotated), component("pin-1", plain)]
    assert pmi.carried(top) == {"brk.sldprt": 3} and "annotations of brk.sldprt (3) are not" in pmi.left_out(top, "AP203") and "(.easm)" in pmi.left_out(top, "AP203")
    assert pmi.left_out(plain, "AP214") is None and pmi.shown(plain, tmp_path / "x.eprt") == {}
    assert pmi.shown(annotated, _edrawings(tmp_path / "x.eprt", 3)) == {"pmi": "present"}
    assert pmi.shown(annotated, _edrawings(tmp_path / "x.eprt", 2))["pmi"] == "not confirmed"
    annotated.GetAnnotations = lambda: 1 / 0  # a count that fails does not spoil an export that is done
    assert pmi.left_out(annotated, "AP214") is None and pmi.shown(annotated, tmp_path / "x.eprt") == {}


def test_a_release_says_that_the_tolerances_are_missing_unless_something_shows_them(kit, monkeypatch):
    def export(path, step_ap="auto", mesh=None):
        Path(path).write_text("issued")
        return {"file": path, "step_protocol": "AP214", **({"pmi_warning": "The 3 datums are not in this file"} if path.endswith("step") else {"pmi": "present"})}

    monkeypatch.setattr(tools_release, "export", export)
    ask = lambda rev, *exports: tools_release.release(rev, "x", "QA", exports=list(exports))
    assert ask("A", "step")["warnings"] == ["A-1_A.step: The 3 datums are not in this file"]
    done = ask("B", "step", "eprt")
    assert "warnings" not in done and [f["file"] for f in done["files"]] == ["top.sldasm", "A-1_B.step", "A-1_B.easm"] and done["files"][2]["pmi"] == "present"


BLOCK = [{"name": "Datum11@Plane1(A)", "kind": "Datum", "label": "A"}, {"name": "Flatness1@Plane1", "kind": "Flatness", "tolerance": 0.0508},
         {"name": "DistanceBetween1@Plane5(12)", "kind": "DistanceBetween", "nominal": 12.0, "plus": 0.127, "minus": -0.127},
         {"name": "Position1@Hole Pattern1", "kind": "Position", "tolerance": 0.5, "lower": 0.2}, {"name": "Angle1@Cone1(45)", "kind": "Angle", "nominal": 45.0, "plus": 1.0, "minus": 0.0}]
MORE = {"Position1@Hole Pattern1": {"datums": "A | B(M)", "modifiers": "Ø(M)"}, "DistanceBetween1@Plane5(12)": {"from": "Plane1"}}


def test_the_rows_of_an_inspection():
    assert [r[:8] for r in pmi.characteristics(BLOCK, MORE)] == [
        [1, "Plane1", "Datum", "A", None, None, None, None],
        [2, "Plane1", "Flatness", None, None, None, 0.0508, "mm"],
        [3, "Plane1 to Plane5", "Distance between", None, 12.0, 11.873, 12.127, "mm"],
        [4, "Hole Pattern1", "Position Ø(M)", "A | B(M)", None, None, 0.5, "mm"],
        [5, "Hole Pattern1", "Position Ø(M), lower segment", None, None, None, 0.2, "mm"],
        [6, "Cone1", "Angle", None, 45.0, 45.0, 46.0, "deg"]]


class Xpert:
    """A DimXpert annotation; the interfaces it has are the ones whose members were given."""

    def __init__(self, name, *interfaces, **members):
        self.Name, self.interfaces = name, interfaces
        self.__dict__.update(members)

    def GetDisplayEntity(self):
        return _annotation(5, "DetailItem2")


def test_the_list_is_written(sw, annotated, tmp_path: Path):
    sw.try_cast = lambda obj, iface: obj if iface in getattr(obj, "interfaces", ()) else None
    vars(sw.C).update(swDimXpertMCM_LMC=1, swDimXpertMCM_MMC=2, swDimXpertPositionZoneType_CylindricalPosition=2, swDimXpertStraightnessZoneType_Cylindrical=1, swDimXpertOrientationZoneType_Cylindrical=1)
    datum = lambda letter: types.SimpleNamespace(Identifier=letter)
    pos = Xpert("Position1@Hole Pattern1", "IDimXpertTolerance", "IDimXpertPositionTolerance", "IDimXpertCompositePositionTolerance", ZoneType=2, Modifier=2,
                PrimaryInLowerTier=True, SecondaryInLowerTier=False, TertiaryInLowerTier=True, GetPrimaryDatums=lambda: (datum("A"), datum("B")),
                GetPrimaryDatumModifiers=lambda: (4, 4), GetSecondaryDatums=lambda: (datum("C"),), GetSecondaryDatumModifiers=lambda: (2,), GetTertiaryDatums=lambda: None)
    dist = Xpert("DistanceBetween1@Plane5(12)", "IDimXpertDistanceBetweenDimTol", GetOriginFeature=lambda: (True, types.SimpleNamespace(Name="Plane1"), 0))
    part = types.SimpleNamespace(GetAnnotations=lambda: [pos, dist, Xpert("Flatness1@Plane1", "IDimXpertTolerance")])  # the last one answers nothing
    out = pmi.write_list(annotated, part, BLOCK, tmp_path / "c.csv", "")
    text = (tmp_path / "c.csv").read_bytes()
    assert text.startswith(b"\xef\xbb\xbfNo.,feature,") and text.decode("utf-8-sig").splitlines()[3:6] == [
        "3,Plane1 to Plane5,Distance between,,12.0,11.873,12.127,mm,,", "4,Hole Pattern1,Position Ø(M),A-B | C(M),,,0.5,mm,,",
        '5,Hole Pattern1,"Position Ø(M), lower segment",A-B,,,0.2,mm,,']
    assert out["characteristics"] == 6 and out["datums_not_read"] == ["Flatness1@Plane1"] and out["not_listed"] == ["DetailItem1", "TXD1"] and "Add them" in out["note"]
    assert out["rows"][0] == {"No.": 1, "feature": "Plane1", "type": "Datum", "datum references": "A"}
    assert pmi.write_list(annotated, part, BLOCK, tmp_path / "c.csv", "ITAR")["marking"] == "ITAR"
    assert (tmp_path / "c.csv").read_text("utf-8-sig").splitlines()[1] == "1,Plane1,Datum,A,,,,,,,ITAR"
    pmi.write_list(annotated, part, BLOCK, tmp_path / "c.xlsx", "ITAR")
    with zipfile.ZipFile(tmp_path / "c.xlsx") as z:
        sheet = z.read("xl/worksheets/sheet1.xml").decode()
    assert "Characteristics of brk, configuration Default - ITAR" in sheet and "<v>11.873</v>" in sheet and "gauge" in sheet
    assert pmi.write_list(annotated, part, [{"name": "CounterBore1@Hole2", "kind": "CounterBore"}], tmp_path / "e.csv", "")["without_values"] == ["CounterBore1@Hole2"]
    with pytest.raises(SwError, match="no DimXpert scheme"):
        pmi.write_list(annotated, part, [], tmp_path / "d.csv", "")


# ------------------------------------------------------------------------------------------ a new revision of an import


@pytest.fixture
def bought(sw, monkeypatch):
    """A saved part with a linked import of A.step, a hole of its own, and an old warning. The files say what they give."""
    monkeypatch.setattr(relink, "SW", sw)
    files = {"A.step": (1000.0, {}), "B.step": (900.0, {}), "C.step": (500.0, {"Hole1": "warning: dangling"}), "same.step": (1000.0, {}), "bad.step": None}
    for n in files:
        (sw.ws / n).write_text(n)
    vars(sw.C).update(swMultiCAD_Enable3DInterconnect=691, swImportNeutralAnalyticalConversion=769)
    part = Doc(sw.ws / "motor.sldprt")
    b = types.SimpleNamespace(part=part, linked=True, toggles={691: False, 769: False}, during=[], reopened=0, given=None, loaded="A.step", code=0, users=[])

    class Data:
        def __init__(self):
            self.file = str(sw.ws / b.loaded)

        GetReferencedFileName = lambda self: self.file
        SetReferencedFileName = lambda self, f: setattr(self, "file", f)

    class Import:
        Name = property(lambda self: f"{b.loaded}<1>")
        Is3DInterconnectFeature = property(lambda self: b.linked)
        Is3DInterconnectUpdateAvailable = property(lambda self: b.given not in (None, b.loaded))
        GetID = lambda self: 7
        GetImportedFeatureParameters = lambda self: (0, Data())

        def SetImportedFeatureParameters(self, data):
            b.given = Path(data.file).name
            return b.code

        def Update3DInterconnectModel(self):
            b.during.append(dict(b.toggles))
            if files[b.given]:
                b.loaded, part.changed = b.given, True
            return bool(files[b.given])

    hole = types.SimpleNamespace(Name="Hole1", Is3DInterconnectFeature=False)
    old = types.SimpleNamespace(Name="Sketch9", Is3DInterconnectFeature=False)
    monkeypatch.setattr(relink.g, "iter_features", lambda doc: [Import(), old, hole])
    monkeypatch.setattr(tools_features, "feature_error", lambda f: ({"Sketch9": "warning: old"} | (files[b.loaded] or (0, {}))[1]).get(f.Name))
    monkeypatch.setattr(tools_features, "_volume", lambda doc: files[b.loaded][0])
    monkeypatch.setattr(tools_inspect, "bounding_box", lambda: {"size": [1, 2, 3]})
    monkeypatch.setattr(tools_doc, "_users", lambda path: b.users)

    def reopen(path):
        assert path == part.path and b.closed == path
        b.loaded, b.given, part.changed = "A.step", None, False
        b.reopened += 1

    monkeypatch.setattr(tools_doc, "open_document", reopen)
    sw.app.CloseDoc = lambda path: setattr(b, "closed", path)
    sw.app.GetUserPreferenceToggle, sw.app.SetUserPreferenceToggle = b.toggles.get, b.toggles.__setitem__
    sw.rebuild = lambda doc: True
    sw.docs = [part]
    b.put = lambda name, feature="a.step<1>", **kw: tools_doc.import_file(name, replace=feature, **kw)
    return b


def test_a_new_revision_goes_behind_an_import(bought, sw):
    out = bought.put("B.step")
    assert (out["feature"], out["volume_before_mm3"], out["volume_after_mm3"], out["size_mm"]) == ("B.step<1>", 1000.0, 900.0, [1, 2, 3])
    assert Path(out["was_file"]).name == "A.step" and Path(out["file"]).name == "B.step" and "broken" not in out and "The volume is the same" not in out["note"]
    assert bought.during == [{691: True, 769: True}] and bought.toggles == {691: False, 769: False} and bought.reopened == 0
    bought.part.changed = False
    bought.put("A.step", "B.step<1>")
    bought.part.changed = False
    assert bought.put("same.step")["note"].startswith("The volume is the same as before")


def test_a_file_that_does_not_fit_is_taken_back(bought):
    with pytest.raises(SwError, match=r"C.step was not put behind 'a.step<1>': these features lose.*Hole1 \(warning: dangling\)\. keep_broken=true.*opened again as it was saved"):
        bought.put("C.step")  # the old warning is not named
    assert bought.loaded == "A.step" and bought.reopened == 1 and bought.toggles == {691: False, 769: False}
    with pytest.raises(SwError, match="SolidWorks could not read bad.step. The part was opened again"):
        bought.put("bad.step")
    bought.code = 2
    with pytest.raises(SwError, match="did not take B.step: the new file is of another type"):
        bought.put("B.step")
    bought.code = 0
    assert bought.put("C.step", keep_broken=True)["broken"] == ["Hole1 (warning: dangling)"] and bought.reopened == 3


def test_an_exchange_needs_a_way_back(bought, sw):
    (sw.ws / "m.x_t").write_text("")
    for ask, said in ((lambda: bought.put("m.x_t"), "keeps no link to a .x_t file"), (lambda: bought.put("B.step", save_as="x"), "leave one of them out"),
                      (lambda: tools_doc.import_file("B.step", keep_broken=True), "goes with replace"),
                      (lambda: bought.put("B.step", "Hole1"), r"'Hole1' is not an import that is linked.*Linked imports in this part: 'A.step<1>'")):
        with pytest.raises(SwError, match=said):
            ask()
    bought.users = ["top.sldasm"]
    with pytest.raises(SwError, match="top.sldasm uses this part and is open. Close it first"):
        bought.put("B.step")
    bought.part.changed = True
    with pytest.raises(SwError, match="Save the part first"):
        bought.put("B.step")
    bought.linked = False
    with pytest.raises(SwError, match="This part has none: it was imported without a link"):
        bought.put("B.step")
    bought.part.kind = 2
    with pytest.raises(SwError, match="works on the import of a part"):
        bought.put("B.step")
    assert bought.during == [] and bought.reopened == 0


def test_an_iges_file_comes_in_with_planes_and_cylinders(sw, monkeypatch):
    """SolidWorks is told to look for them; the option is the user's and is put back, also when the import fails."""
    vars(sw.C).update(swImportNeutralAnalyticalConversion=769, PLANE_TYPE=4001, CYLINDER_TYPE=4002, CONE_TYPE=4003, SPHERE_TYPE=4004, TORUS_TYPE=4005)
    toggles, during = {769: False}, []
    part = Doc(title="m")
    part.GetBodies2 = lambda kind, visible: [1] if kind == 0 else []
    sw.docs, codes, res = [part], [4001] * 6 + [4002, 4006], [(part, 0)]
    sw.app.GetUserPreferenceToggle, sw.app.SetUserPreferenceToggle = toggles.get, toggles.__setitem__
    sw.app.LoadFile4 = lambda *a: (during.append(toggles[769]), res[0])[1]
    monkeypatch.setattr(tools_doc.g, "faces", lambda doc: [types.SimpleNamespace(GetSurface=lambda c=c: types.SimpleNamespace(Identity=lambda: c)) for c in codes])
    monkeypatch.setattr(tools_inspect, "bounding_box", lambda: {"size": [1, 2, 3]})
    monkeypatch.setattr(tools_doc, "doc_summary", lambda d: {})
    for n in ("m.igs", "m.step"):
        (sw.ws / n).write_text("")
    out = tools_doc.import_file("m.igs")
    assert out["faces"] == {"plane": 6, "cylinder": 1, "freeform": 1} and "hint" not in out and during == [True] and toggles == {769: False}
    codes[:] = [4006] * 8
    assert "ask for a STEP or Parasolid file" in tools_doc.import_file("m.igs")["hint"]
    assert not {"faces", "hint"} & set(tools_doc.import_file("m.step")) and during == [True, True, False]
    part.GetBodies2 = lambda kind, visible: [1] * 5 if kind == 1 else []
    assert "came in as 5 open surface bodies and no solid. knit_surfaces" in tools_doc.import_file("m.step")["hint"]
    res[0] = (None, 3)
    with pytest.raises(SwError, match="could not import m.igs"):
        tools_doc.import_file("m.igs")
    assert toggles == {769: False}
