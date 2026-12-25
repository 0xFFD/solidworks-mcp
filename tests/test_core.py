"""The runtime under the tools: audit log, path policy, read-only mode, dialogs, command line and client setup."""

import asyncio
import json
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

from solidworks_mcp import audit, cli, com, config, geometry, install, registry
from solidworks_mcp.config import Settings
from solidworks_mcp.dialogs import Dialog, Watch
from solidworks_mcp.errors import SwError
from solidworks_mcp.registry import DESTRUCTIVE, READ_ONLY, WRITES, App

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


# ------------------------------------------------------------------------------------------ client setup


def _claude(tmp_path: Path, monkeypatch, answers: dict[str, int]):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd[2])
        return types.SimpleNamespace(returncode=answers[cmd[2]], stdout="", stderr="")

    monkeypatch.setattr(install.shutil, "which", lambda name: "claude")
    monkeypatch.setattr(install.subprocess, "run", run)
    t = install.Target("claude-code", "Claude Code", tmp_path / ".claude.json", tmp_path, "claude-code")
    t.path.write_text(json.dumps({"mcpServers": {"solidworks": {"command": "old"}, "ü": {"command": "x"}}}), encoding="utf-8-sig")
    return t, calls


def test_claude_code_configuration_is_backed_up_and_the_answer_told(tmp_path: Path, monkeypatch):
    spec = install.Launch("python", ["-m", "solidworks_mcp"])
    t, calls = _claude(tmp_path, monkeypatch, {"remove": 0, "add": 0})
    assert "claude mcp add" in install.apply(t, spec) and calls == ["remove", "add"]
    assert (tmp_path / ".claude.json.bak-solidworks-mcp").exists()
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


# ------------------------------------------------------------------------------------------ SolidWorks failing


class _Session:
    def __init__(self, answers: bool):
        self.answers = answers

    def RevisionNumber(self):  # noqa: N802 - the SolidWorks name
        if not self.answers:
            raise OSError("gone")
        return "34.4.1"


@pytest.mark.parametrize("code", [-2147417848, -2147417851])  # disconnected, server fault
@pytest.mark.parametrize("running", [True, False])
def test_a_fault_inside_a_call_is_told_from_a_crash(monkeypatch, code, running):
    pywintypes = pytest.importorskip("pywintypes")
    monkeypatch.setattr(com.SW, "_app", _Session(running))
    text = registry._explain("breakout_section", pywintypes.com_error(code, "x", None, None))
    assert ("still running" in text) == running
    if code == -2147417848:
        assert ("closed or crashed" in text) != running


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


def test_memory_left_is_a_plausible_amount():
    left = com.memory_left()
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
