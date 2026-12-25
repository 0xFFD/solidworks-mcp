"""The runtime under the tools: audit log, path policy, read-only mode, dialogs, command line and client setup."""

import asyncio
import contextlib
import json
import math
import subprocess
import sys
import threading
import types
from pathlib import Path

import guard
import pytest
import tomlkit

from solidworks_mcp import audit, cli, com, config, geometry, install, registry
from solidworks_mcp.config import Settings
from solidworks_mcp.dialogs import Dialog, Watch
from solidworks_mcp.errors import SwError
from solidworks_mcp.registry import DESTRUCTIVE, READ_ONLY, WRITES, App

# ------------------------------------------------------------------------------------------ no SolidWorks in unit tests


def test_no_unit_test_connects(tmp_path: Path):
    """Not from another folder either, where conftest.py is not read, nor when the code under test puts up with errors."""
    here = Path(__file__).parent
    assert [p.name for p in here.glob("test_*.py") if "integration" not in p.name and "\nimport guard" not in p.read_text(encoding="utf-8")] == []
    with pytest.raises(guard.Refused, match="tried to connect"), contextlib.suppress(Exception):
        com.SW.app  # noqa: B018
    (tmp_path / "test_scratch.py").write_text(f"""
import contextlib, sys
sys.path.insert(0, {str(here)!r})
import win32com.client
from test_doc import RevisionTable
from solidworks_mcp import com
win32com.client.GetActiveObject = win32com.client.Dispatch = lambda name: print("REACHED")  # were the guard to fail

def test_it():
    with contextlib.suppress(Exception):
        com.SW.C
""")
    ran = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)], cwd=tmp_path, capture_output=True, text=True)
    assert ran.returncode == 1 and "A unit test tried to connect to SolidWorks" in ran.stdout and "REACHED" not in ran.stdout, ran.stdout


# ------------------------------------------------------------------------------------------ audit


def test_two_servers_share_one_audit_log(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    a, b = audit.AuditLog(log), audit.AuditLog(log)
    for i in range(4):
        (a if i % 2 else b).record("t", {"i": i}, True)
    ok, n, msg = audit.verify(log)
    assert ok and n == 4, msg


def test_audit_from_several_processes(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    code = ("import sys; from pathlib import Path; from solidworks_mcp.audit import AuditLog\n"
            "a = AuditLog(Path(sys.argv[1]))\nfor i in range(40): a.record('t', {'i': i, 'who': sys.argv[2]}, True)")
    running = [subprocess.Popen([sys.executable, "-c", code, str(log), str(k)]) for k in range(3)]
    assert [p.wait(60) for p in running] == [0, 0, 0]
    ok, n, msg = audit.verify(log)
    assert ok and n == 120, msg


def test_audit_goes_on_after_an_interrupted_write(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    audit.AuditLog(log).record("first", {}, True)
    with open(log, "ab") as f:
        f.write(b'{"seq": 2, "time": "2026-')  # the machine lost power here
    ok, n, msg = audit.verify(log)
    assert not ok and n == 1 and "line 2" in msg
    audit.AuditLog(log).record("second", {}, True)
    ok, n, msg = audit.verify(log)
    assert ok and n == 2 and "Line 2 holds no record" in msg


def test_audit_head_shows_what_the_chain_cannot(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    a = audit.AuditLog(log)
    assert a.head() is None
    for i in range(3):
        a.record("t", {"i": i}, True)
    head = a.head()
    assert head["seq"] == 3
    noted = (head["seq"], head["hash"][:16])
    assert audit.verify(log, noted)[0]

    lines = log.read_text(encoding="utf-8").splitlines()
    log.write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")  # the last record is cut off
    assert audit.verify(log)[0]
    ok, _, msg = audit.verify(log, noted)
    assert not ok and "missing" in msg

    log.unlink()
    a = audit.AuditLog(log)
    for i in range(3):
        a.record("t", {"i": -i}, True)
    ok, _, msg = audit.verify(log, noted)
    assert not ok and "written anew" in msg


def test_audit_keeps_text_the_terminal_could_not_print(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    audit.AuditLog(log).record("add_note", {"text": "Ø6.6 \ud83d", 3: ("a", 1)}, True)  # half an emoji, a number as key
    assert audit.verify(log)[:2] == (True, 1)


def test_audit_names_the_document_before_and_after(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    a = audit.AuditLog(log)
    a.record("extrude", {}, True, document="Part1", document_after="Part1")
    a.record("open_document", {}, True, document="Part1", document_after="C:\\ws\\b.sldprt")
    first, second = (json.loads(x) for x in log.read_text(encoding="utf-8").splitlines())
    assert "document_after" not in first and second["document_after"].endswith("b.sldprt")


# ------------------------------------------------------------------------------------------ paths and settings


@pytest.fixture
def ws(tmp_path: Path) -> App:
    (tmp_path / "ws").mkdir()
    return App(Settings(workspace=tmp_path / "ws", audit_enabled=False))


def test_network_paths_are_refused_without_a_look(ws: App, monkeypatch):
    looked = []
    resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda self, *a, **k: (looked.append(str(self)), resolve(self, *a, **k))[1])
    for path in (r"\\evil\share\a.step", "//evil/share/a.step", r"\\?\UNC\evil\share\a.step", r"\\.\pipe\x"):
        with pytest.raises(SwError, match="outside the allowed folders"):
            ws.path(path, must_exist=True)
    assert not [p for p in looked if "evil" in p or "pipe" in p]


def test_a_share_given_as_root_is_allowed(tmp_path: Path, monkeypatch):
    share = Path(r"\\server\cad")
    monkeypatch.setattr(Path, "resolve", lambda self, *a, **k: self)
    monkeypatch.setattr(Path, "is_dir", lambda self: False)
    monkeypatch.setattr(Path, "mkdir", lambda self, **k: None)
    a = App(Settings(workspace=tmp_path, extra_roots=[share], audit_enabled=False))
    assert a.path(r"\\server\cad\parts\a.sldprt") == share / "parts" / "a.sldprt"
    with pytest.raises(SwError):
        a.path(r"\\server\other\a.sldprt")


def test_a_folder_is_no_file_name(ws: App):
    for path in (".", str(ws.settings.workspace), "sub/.."):
        with pytest.raises(SwError, match="folder"):
            ws.path(path)


def test_releases_are_written_by_release_only(ws: App):
    target = "releases/P-1/A/P-1_A.step"
    with pytest.raises(SwError, match="releases folder"):
        ws.path(target)
    with ws.releasing():
        p = ws.path(target)
    p.write_text("x")
    assert ws.path(target, must_exist=True) == p  # reading it is fine
    with pytest.raises(SwError):
        ws.path(target)


def test_overwrite_is_asked_for(ws: App):
    p = ws.path("a.sldprt", overwrite=False)
    p.write_text("x")
    with pytest.raises(SwError, match="overwrite=true"):
        ws.path("a.sldprt", overwrite=False)
    assert ws.path("a.sldprt") == p


def test_settings_from_the_environment_are_full_paths(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SOLIDWORKS_MCP_WORKSPACE", "ws")
    monkeypatch.setenv("SOLIDWORKS_MCP_ROOTS", f' "{tmp_path / "a b"}" {config.os.pathsep} {config.os.pathsep}rel')
    monkeypatch.setenv("SOLIDWORKS_MCP_AUDIT_LOG", "log.jsonl")
    s = Settings.from_env()
    assert s.workspace == tmp_path / "ws" and s.audit_log == tmp_path / "log.jsonl"
    assert s.extra_roots == [tmp_path / "a b", tmp_path / "rel"]


# ------------------------------------------------------------------------------------------ calls


@pytest.fixture
def server(tmp_path: Path, monkeypatch):
    """A place to register tools and call them as the server does, with an audit log."""
    monkeypatch.setattr(registry, "TOOLS", [])
    monkeypatch.setattr(registry, "APP", None)
    monkeypatch.setattr(registry, "_active_title", lambda: "Part1")
    monkeypatch.setattr(com, "memory_left", lambda: 8.0)  # results carry a warning when this machine is short of memory

    def start(**kw):
        return registry.configure(Settings(workspace=tmp_path, **kw))

    def log():
        return [json.loads(x) for x in (tmp_path / "audit" / "audit.jsonl").read_text(encoding="utf-8").splitlines()]

    return types.SimpleNamespace(start=start, log=log, tool=lambda name: next(f for f, _ in registry.TOOLS if f.__name__ == name))


def test_read_only_lets_a_mixed_tool_look(server):
    @registry.tool(WRITES, changes=lambda a: bool(a["set"]))
    def props(set: dict | None = None):
        return {"PartNo": "1"}

    @registry.tool(READ_ONLY, changes=lambda a: a["save_as"] is not None)
    def shot(save_as: str | None = None):
        return "ok"

    @registry.tool(DESTRUCTIVE)
    def wipe():
        return "gone"

    server.start(read_only=True)
    assert json.loads(server.tool("props")()) == {"PartNo": "1"}
    assert server.tool("shot")() == "ok"
    for name, args in (("props", {"set": {"a": "b"}}), ("shot", {"save_as": "x.png"}), ("wipe", {})):
        with pytest.raises(SwError, match="read-only mode"):
            server.tool(name)(**args)
    assert [r["ok"] for r in server.log()] == [True, True, False, False, False]
    server.start()
    assert server.tool("wipe")() == "gone"


def test_a_call_that_cannot_be_recorded_is_not_made(server, tmp_path: Path):
    made = []

    @registry.tool(WRITES)
    def make():
        made.append(1)

    (tmp_path / "audit.jsonl").mkdir()  # a folder where the log should be
    server.start(audit_log=tmp_path / "audit.jsonl")
    with pytest.raises(SwError, match="was not called: the audit log cannot be written"):
        server.tool("make")()
    assert not made


def test_refused_arguments_and_unknown_tools_are_recorded(tmp_path: Path, monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError

    from solidworks_mcp import server as srv

    monkeypatch.setattr(registry, "APP", None)
    registry.configure(Settings(workspace=tmp_path))
    for name, args in (("extrude", {"depth": "deep"}), ("no_such_tool", {"x": 1})):
        with pytest.raises(ToolError):
            asyncio.run(srv.mcp.call_tool(name, args))
    records = [json.loads(x) for x in (tmp_path / "audit" / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(r["tool"], r["args"], r["ok"]) for r in records] == [("extrude", {"depth": "deep"}, False), ("no_such_tool", {"x": 1}, False)]


def test_unknown_parameters_are_refused_not_dropped(tmp_path: Path, monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError

    from solidworks_mcp import server as srv

    monkeypatch.setattr(registry, "APP", None)
    registry.configure(Settings(workspace=tmp_path))
    sent = {"save_changes": True}
    with pytest.raises(ToolError, match=r"no parameter save_changes \(did you mean save\?\), so nothing was done"):
        asyncio.run(srv.mcp.call_tool("close_document", sent))
    record = json.loads((tmp_path / "audit" / "audit.jsonl").read_text(encoding="utf-8"))
    assert (record["tool"], record["args"], record["ok"]) == ("close_document", sent, False)


def test_the_live_tests_use_parameters_that_exist():
    import ast
    import inspect

    from solidworks_mcp import server as srv

    params = {fn.__name__: set(inspect.signature(fn).parameters) for fn, _ in srv.TOOLS}
    wrong, seen = [], 0
    for path in sorted(Path(__file__).parent.glob("test_integration*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("call", "fails") and node.args \
                    and isinstance(node.args[0], ast.Constant) and node.args[0].value in params:
                seen += 1
                wrong += [f"{path.name}:{node.lineno} {node.args[0].value}({k.arg})" for k in node.keywords if k.arg and k.arg not in params[node.args[0].value]]
    assert seen > 500 and not wrong


# ------------------------------------------------------------------------------------------ dialogs


def test_watch_tells_a_question_from_progress():
    now, busy, shown = [0.0], [0.0], [[Dialog(hwnd=7, pid=1, title="SOLIDWORKS", text="Save changes?", buttons=("Yes", "No"))]]
    w = Watch(20, dialogs=lambda: shown[0], cpu=lambda pid: busy[0], clock=lambda: now[0])
    assert w.look() is None
    now[0] = 25
    busy[0] = 24.0  # SolidWorks computes behind it: a progress window
    assert w.look() is None
    now[0] = 50
    assert "Save changes?" in str(w.look())
    shown[0] = []
    assert w.look() is None


def test_a_call_behind_a_dialog_is_given_up_and_a_waiting_one_withdrawn(monkeypatch):
    monkeypatch.setattr(com, "LOOK_EVERY", 0.02)
    dialog = Dialog(hwnd=7, pid=1, title="SOLIDWORKS", text="Continue?", buttons=("OK",))
    monkeypatch.setattr(com, "Watch", lambda patience: types.SimpleNamespace(look=lambda: dialog))
    thread, answered, ran = com._ComThread(), threading.Event(), []
    with pytest.raises(com.Waiting, match="Continue") as first:
        thread.run(lambda: (answered.wait(10), "done")[1])
    with pytest.raises(com.Waiting, match="was not made") as second:
        thread.run(lambda: ran.append(1))
    assert second.value.running is None
    answered.set()
    assert first.value.running.result(5) == "done"
    monkeypatch.setattr(com, "Watch", lambda patience: types.SimpleNamespace(look=lambda: None))
    assert thread.run(lambda: 5) == 5 and not ran


def test_the_record_of_a_call_left_at_a_dialog_names_its_document(server, monkeypatch):
    monkeypatch.setattr(com, "LOOK_EVERY", 0.02)
    dialog = Dialog(hwnd=7, pid=1, title="SOLIDWORKS", text="Continue?", buttons=("OK",))
    monkeypatch.setattr(com, "Watch", lambda patience: types.SimpleNamespace(look=lambda: dialog))
    monkeypatch.setattr(registry, "on_com", com._ComThread().run)
    answered = threading.Event()

    @registry.tool(WRITES)
    def rebuild():
        answered.wait(10)
        return "done"

    server.start()
    with pytest.raises(com.Waiting, match="Continue"):
        server.tool("rebuild")()
    first = server.log()[0]
    assert first["ok"] is False and first["document"] == "Part1" and first.get("document_after", "Part1") == "Part1"
    answered.set()
    for _ in range(200):
        if len(server.log()) == 2:
            break
        threading.Event().wait(0.02)
    assert (server.log()[1]["ok"], server.log()[1]["note"]) == (True, "finished after its dialog was answered")


# ------------------------------------------------------------------------------------------ references


def test_component_references_with_a_path():
    assert geometry.component_of("face@Sub-1/Bolt-2/1,-2.5,3e-3") == "Sub-1/Bolt-2"
    assert geometry.component_of("vertex@Bolt-2/1,2,3") == "Bolt-2"
    assert geometry.component_of("edge@1,2,3") is None
    with pytest.raises(SwError, match="expected face@x,y,z"):
        geometry.resolve(None, "face@1,2")


def test_component_names_are_not_guessed(monkeypatch):
    names = ["Sub-1/Bolt-1", "Sub-2/Bolt-1", "Sub-1", "Sub-1/Nut-1", "Bolt-2", "Sub-1/Bolt-2"]
    monkeypatch.setattr(geometry, "doc_kind", lambda doc: "assembly")
    monkeypatch.setattr(geometry, "components", lambda doc: [types.SimpleNamespace(Name2=n) for n in names])
    find = lambda n: geometry.find_component(None, n).Name2
    assert find("Bolt-2") == "Bolt-2"  # the top-level one, not the first with that last part
    assert find("Nut-1") == "Sub-1/Nut-1" and find("Sub-2/Bolt-1") == "Sub-2/Bolt-1"
    with pytest.raises(SwError, match="several sub-assemblies: Sub-1/Bolt-1, Sub-2/Bolt-1"):
        find("Bolt-1")


def _plate(z: float):
    """A 50 x 40 mm face at height z, as SolidWorks answers for it (metres)."""
    surface = types.SimpleNamespace(IsCylinder=lambda: False, IsCone=lambda: False, IsSphere=lambda: False, IsTorus=lambda: False)
    return types.SimpleNamespace(GetClosestPointOn=lambda x, y, _: (min(max(x, 0), 0.05), min(max(y, 0), 0.04), z), GetSurface=lambda: surface)


def _half_bore(side: int):
    surface = types.SimpleNamespace(IsCylinder=lambda: True, CylinderParams=[0, 0, 0, 0, 0, 1, 0.005])
    return types.SimpleNamespace(GetClosestPointOn=lambda x, y, z: (side * abs(x), y, z), GetSurface=lambda: surface)


def test_the_point_given_for_a_face_lies_inside_it(monkeypatch):
    monkeypatch.setattr(geometry.SW, "cast_all", lambda objs, iface: list(objs))
    bore = types.SimpleNamespace(GetClosestPointOn=lambda x, y, z: (0.01, 0.0, 0.01))
    outside = types.SimpleNamespace(GetClosestPointOn=lambda x, y, z: (0.03, y, 0.01))
    # a washer 60 x 60 with a 20 mm bore: the nearest point to its middle is on the bore
    triangles = [0.01, 0, 0.01, 0.03, -0.03, 0.01, 0.03, 0.03, 0.01, 0.01, 0, 0.01, 0.03, 0.03, 0.01, 0.007, 0.007, 0.01]
    washer = types.SimpleNamespace(GetClosestPointOn=lambda x, y, z: (x, y, 0.01) if math.hypot(x, y) >= 0.01 else (0.01, 0.0, 0.01),
                                   GetEdges=lambda: [bore, outside], GetTessTriangles=lambda metres: triangles)
    assert geometry._inner_point(washer, [0, 0, 0.01], True) == pytest.approx([0.07 / 3, 0, 0.01])
    assert geometry._inner_point(washer, [0.02, 0, 0.01], True) == [0.02, 0, 0.01]


def test_a_point_on_a_boundary_is_not_a_guess(monkeypatch):
    side = _plate(0)
    side.GetClosestPointOn = lambda x, y, z: (min(max(x, 0), 0.05), 0.0, min(max(z, 0), 0.01))
    monkeypatch.setattr(geometry.SW, "cast", lambda obj, iface: obj)
    monkeypatch.setattr(geometry, "surface_bodies", lambda doc: [])
    monkeypatch.setattr(geometry, "faces", lambda doc, comp=None: [_plate(0.01), side])
    assert geometry.resolve(None, "face@25,20,10").obj is not None
    with pytest.raises(SwError, match=r"where 2 faces meet \(face:0, face:1\)"):
        geometry.resolve(None, "face@25,0,10")
    monkeypatch.setattr(geometry, "faces", lambda doc, comp=None: [_half_bore(1), _half_bore(-1)])
    assert geometry.resolve(None, "face@0,5,3").obj is not None  # the seam of one bore
    monkeypatch.setattr(geometry, "edges", lambda doc, comp=None: [_plate(0), _plate(0)])
    with pytest.raises(SwError, match="where 2 edges meet"):
        geometry.resolve(None, "edge@0,0,0")


# ------------------------------------------------------------------------------------------ command line


def test_serve_is_the_default_command(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "cmd_serve", lambda ns: seen.append(ns) or 0)
    assert cli.main([]) == 0 and cli.main(["--read-only"]) == 0 and cli.main(["serve", "--no-audit"]) == 0
    assert [(n.read_only, n.no_audit) for n in seen] == [(False, False), (True, False), (False, True)]


def test_verify_audit_command(tmp_path: Path, capsys):
    log = tmp_path / "audit.jsonl"
    assert cli.main(["verify-audit", str(log)]) == 2
    assert "NO LOG" in capsys.readouterr().out
    a = audit.AuditLog(log)
    a.record("t", {}, True)
    head = a.head()["hash"]
    assert cli.main(["verify-audit", str(log)]) == 0
    assert head in capsys.readouterr().out
    assert cli.main(["verify-audit", str(log), "--expect-seq", "1", "--expect-hash", head[:12]]) == 0
    assert cli.main(["verify-audit", str(log), "--expect-seq", "2", "--expect-hash", head[:12]]) == 1
    assert cli.main(["verify-audit", str(log), "--expect-seq", "1"]) == 2
    for blank in ("", "  "):  # an empty variable in a script proves nothing
        assert cli.main(["verify-audit", str(log), "--expect-seq", "1", "--expect-hash", blank]) == 2


# ------------------------------------------------------------------------------------------ client setup


def _claude(tmp_path: Path, monkeypatch, answers: dict[str, int]):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd[2])
        if cmd[2] == "remove" and answers["remove"] == 0:
            data = json.loads(t.path.read_text(encoding="utf-8-sig"))
            data["mcpServers"].pop("solidworks", None)
            t.path.write_text(json.dumps(data), encoding="utf-8")
        if cmd[2] == "add":
            calls.append(cmd[cmd.index("solidworks") + 1:cmd.index("--")])
        return types.SimpleNamespace(returncode=answers[cmd[2]], stdout="", stderr="")

    monkeypatch.setattr(install.shutil, "which", lambda name: "claude")
    monkeypatch.setattr(install.subprocess, "run", run)
    t = install.Target("claude-code", "Claude Code", tmp_path / ".claude.json", tmp_path, "claude-code")
    t.path.write_text(json.dumps({"mcpServers": {"solidworks": {"command": "old", "env": {"A": "1"}}, "ü": {"command": "x"}}}), encoding="utf-8-sig")
    return t, calls


def test_claude_code_configuration_is_backed_up_and_the_answer_told(tmp_path: Path, monkeypatch):
    spec = install.Launch("python", ["-m", "solidworks_mcp"])
    t, calls = _claude(tmp_path, monkeypatch, {"remove": 0, "add": 0})
    assert "claude mcp add" in install.apply(t, spec) and calls == ["remove", "add", ["--env", "A=1"]]
    assert (tmp_path / ".claude.json.bak-solidworks-mcp").exists()
    t, _ = _claude(tmp_path, monkeypatch, {"remove": 0, "add": 1})  # taken out, but not put in again: the file is edited
    assert install.apply(t, spec) == "written (kept your env)"
    entry = json.loads(t.path.read_text(encoding="utf-8"))["mcpServers"]["solidworks"]
    assert (entry["command"], entry["env"]) == ("python", {"A": "1"})
    t, _ = _claude(tmp_path, monkeypatch, {"remove": 0, "add": 0})
    assert "claude mcp remove" in install.apply(t, spec, remove=True)

    t, _ = _claude(tmp_path, monkeypatch, {"remove": 1, "add": 1})  # the command fails: the file is edited instead
    assert install.apply(t, spec, remove=True) == "removed"
    assert list(json.loads(t.path.read_text(encoding="utf-8"))["mcpServers"]) == ["ü"]
    assert install.apply(t, spec, remove=True) == "not present"


def test_client_files_that_are_not_what_they_should_be(tmp_path: Path):
    spec = install.Launch("python", [])
    for text in ("[1, 2]", '{"mcpServers": []}', "{ // a comment\n}"):
        t = install.Target("cursor", "Cursor", tmp_path / "mcp.json", tmp_path, "mcpServers")
        t.path.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError, match="by hand"):
            install.apply(t, spec)
        assert t.path.read_text(encoding="utf-8") == text
    t.path.write_text('{"mcpServers": null}', encoding="utf-8")
    assert install.apply(t, spec) == "written"
    codex = install.Target("codex", "Codex CLI", tmp_path / "config.toml", tmp_path, "codex")
    codex.path.write_text("a = = 1", encoding="utf-8")
    with pytest.raises(ValueError, match="TOML"):
        install.apply(codex, spec)


def test_codex_keeps_every_other_server_or_changes_nothing(tmp_path: Path):
    spec = install.Launch("python", [])
    codex = install.Target("codex", "Codex CLI", tmp_path / "config.toml", tmp_path, "codex")
    split = '[mcp_servers.solidworks]\ncommand = "old"\n\n[mcp_servers.other]\ncommand = "keep"\n\n[mcp_servers.solidworks.env]\nA = "1"\n'
    codex.path.write_text(split, encoding="utf-8")
    assert install.apply(codex, spec) == "written (kept your env)"
    servers = tomlkit.parse(codex.path.read_text(encoding="utf-8")).unwrap()["mcp_servers"]
    assert servers["other"] == {"command": "keep"} and servers["solidworks"]["command"] == "python" and servers["solidworks"]["env"] == {"A": "1"}
    assert install.apply(codex, spec, remove=True) == "removed" and "other" in codex.path.read_text(encoding="utf-8")
    codex.path.unlink()
    assert install.apply(codex, spec) == install.apply(codex, spec) == "written"  # nothing of the user's own in it
    inline = 'mcp_servers = { solidworks = { command = "old" }, other = { command = "keep" } }\n'
    codex.path.write_text(inline, encoding="utf-8")
    with contextlib.suppress(ValueError):
        install.apply(codex, spec)
    assert tomlkit.parse(codex.path.read_text(encoding="utf-8")).unwrap()["mcp_servers"]["other"] == {"command": "keep"}


# ------------------------------------------------------------------------------------------ SolidWorks failing


class _Session:
    """A SolidWorks that answers, is busy, or is gone."""

    def __init__(self):
        self.state, self.CommandInProgress = "answers", False

    def RevisionNumber(self):  # noqa: N802 - the SolidWorks name
        import pywintypes

        if self.state != "answers":
            raise pywintypes.com_error({"busy": -2147418111, "gone": -2147023174}[self.state], self.state, None, None)
        return "34.4.1"


@pytest.fixture
def session(server, monkeypatch):
    pytest.importorskip("pywintypes")
    sw = _Session()
    monkeypatch.setattr(com.SW, "_app", sw)
    server.start()
    return sw


@pytest.mark.parametrize("code", [-2147417848, -2147417851])  # disconnected, server fault
def test_a_fault_inside_a_call_is_told_from_a_crash(server, session, monkeypatch, code):
    import pywintypes

    @registry.tool(WRITES)
    def fault():
        raise pywintypes.com_error(code, "x", None, None)

    @registry.tool(WRITES)
    def crash():
        session.state = "gone"
        raise pywintypes.com_error(-2147023174, "x", None, None)

    @registry.tool(WRITES)
    def crash_and_restart():  # the tool's own clean-up, or a call that waited, starts SolidWorks again
        monkeypatch.setattr(com.SW, "_app", _Session())
        raise pywintypes.com_error(code, "x", None, None)

    with pytest.raises(SwError, match="still running"):
        server.tool("fault")()
    with pytest.raises(SwError) as e:
        server.tool("crash_and_restart")()
    assert "still running" not in str(e.value)
    monkeypatch.setattr(com.SW, "_app", session)
    with pytest.raises(SwError, match="closed or crashed"):
        server.tool("crash")()


def test_a_call_that_waited_behind_a_crash_does_not_hide_it(server, session, monkeypatch):
    import pywintypes

    crashed, queued = threading.Event(), threading.Event()

    @registry.tool(WRITES)
    def crash():
        crashed.set()
        queued.wait(5)
        session.state = "gone"
        raise pywintypes.com_error(-2147023174, "x", None, None)

    @registry.tool(READ_ONLY)
    def look():
        com.SW._app = _Session()  # connects again

    def wait_in_line():
        crashed.wait(5)
        t = threading.Timer(0.3, queued.set)  # after this call has been handed over
        t.start()
        server.tool("look")()

    other = threading.Thread(target=wait_in_line)
    other.start()
    with pytest.raises(SwError, match="closed or crashed"):
        server.tool("crash")()
    other.join(5)


def test_a_busy_solidworks_is_not_taken_for_a_closed_one(server, session, monkeypatch):
    monkeypatch.setattr(com.SW, "_connect", lambda: pytest.fail("connected again"))

    @registry.tool(READ_ONLY)
    def look():
        return com.SW.app.RevisionNumber()

    session.state = "busy"
    with pytest.raises(SwError, match="SolidWorks is busy"):
        server.tool("look")()
    assert com.SW._app is session
    session.state = "answers"
    assert server.tool("look")() == "34.4.1" and session.CommandInProgress is False


def test_a_refused_end_of_a_batch_is_made_up_for(monkeypatch):
    pywintypes = pytest.importorskip("pywintypes")

    class Counting(_Session):
        def __setattr__(self, name, value):
            if name == "CommandInProgress" and "count" in self.__dict__:
                if self.state == "busy":
                    raise pywintypes.com_error(-2147418111, "busy", None, None)
                self.count += 1 if value else -1
            else:
                super().__setattr__(name, value)

    app, sw = Counting(), com.SolidWorks()
    app.count, sw._app = 0, app
    with sw.batch():
        assert sw.app.count == 1
        app.state = "busy"
    app.state = "answers"
    for _ in range(2):
        with sw.batch():
            assert sw.app.count == 1
        assert app.count == 0


def test_an_error_a_tool_explains_itself(session):
    import pywintypes

    lost = pywintypes.com_error(-2147023170, "call failed", None, None)
    assert "still running" in registry._explain("release", lost)
    session.state = "gone"
    assert "closed or crashed" in registry._explain("release", lost)


def test_low_memory_is_reported_with_results_and_errors(monkeypatch, tmp_path: Path):
    registered = len(registry.TOOLS)
    monkeypatch.setattr(registry, "APP", App(Settings(workspace=tmp_path)))

    @registry.tool(READ_ONLY)
    def look() -> dict:
        return {"n": 1}

    @registry.tool(READ_ONLY)
    def load() -> dict:
        raise SwError("Could not load plate.sldprt.")

    (looked, _), (loaded, _) = registry.TOOLS[registered:]
    del registry.TOOLS[registered:]
    monkeypatch.setattr(com, "memory_left", lambda: 8.0)
    assert json.loads(looked()) == {"n": 1}
    with pytest.raises(SwError, match=r"plate\.sldprt\.$"):
        loaded()
    monkeypatch.setattr(com, "memory_left", lambda: 0.7)
    out = json.loads(looked())
    assert out["n"] == 1 and "0.7 GB" in out["memory_warning"]
    with pytest.raises(SwError, match=r"plate\.sldprt\. Windows has only 0\.7 GB"):
        loaded()


def test_memory_left_is_a_plausible_amount(memory_left=com.memory_left):  # conftest.py puts another in its place
    left = memory_left()
    assert left is None or 0 < left < 100_000


def test_a_batch_can_be_interrupted(monkeypatch):
    sw = com.SolidWorks()
    sw._app = types.SimpleNamespace(RevisionNumber=lambda: "34.4.1", CommandInProgress=False)
    with sw.batch():
        assert sw.app.CommandInProgress is True
        with sw.unbatched():
            assert sw.app.CommandInProgress is False
        assert sw.app.CommandInProgress is True
    assert sw._app.CommandInProgress is False
    with sw.unbatched():  # nothing to interrupt
        assert sw.app.CommandInProgress is False
