"""Register the server with MCP clients: Claude Code, Claude Desktop, Codex CLI, Cursor, VS Code,
Windsurf, Gemini CLI and opencode. SolidWorks runs on Windows, so every path here is a Windows path."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import tomlkit

NAME = "solidworks"


@dataclass
class Launch:
    command: str
    args: list[str]

    @property
    def argv(self) -> list[str]:
        return [self.command, *self.args]


def launch(server_args: list[str]) -> Launch:
    return Launch(sys.executable, ["-m", "solidworks_mcp", "serve", *server_args])


@dataclass
class Target:
    key: str
    label: str
    path: Path
    marker: Path  # existence means the client is installed
    fmt: str  # mcpServers | claude-code | vscode | opencode | codex | gemini

    def describe(self) -> str:
        return f"{self.label} {self.path}"


def targets() -> list[Target]:
    h = Path.home()
    appdata = Path(os.environ.get("APPDATA") or h / "AppData" / "Roaming")
    codex_home = Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME") else h / ".codex"
    return [
        Target("claude-code", "Claude Code", h / ".claude.json", h / ".claude", "claude-code"),
        Target("claude-desktop", "Claude Desktop", appdata / "Claude" / "claude_desktop_config.json", appdata / "Claude", "mcpServers"),
        Target("codex", "Codex CLI", codex_home / "config.toml", codex_home, "codex"),
        Target("cursor", "Cursor", h / ".cursor" / "mcp.json", h / ".cursor", "mcpServers"),
        Target("vscode", "VS Code", appdata / "Code" / "User" / "mcp.json", appdata / "Code" / "User", "vscode"),
        Target("windsurf", "Windsurf", h / ".codeium" / "windsurf" / "mcp_config.json", h / ".codeium" / "windsurf", "mcpServers"),
        Target("gemini", "Gemini CLI", h / ".gemini" / "settings.json", h / ".gemini", "gemini"),
        Target("opencode", "opencode", h / ".config" / "opencode" / "opencode.json", h / ".config" / "opencode", "opencode"),
    ]


def entry_for(fmt: str, spec: Launch) -> dict:
    if fmt == "claude-code":
        return {"type": "stdio", "command": spec.command, "args": spec.args, "env": {}}
    if fmt == "vscode":
        return {"type": "stdio", "command": spec.command, "args": spec.args}
    if fmt == "opencode":
        return {"type": "local", "command": spec.argv, "enabled": True}
    if fmt == "codex":
        return {"command": spec.command, "args": spec.args, "startup_timeout_sec": 60, "tool_timeout_sec": 600}
    if fmt == "gemini":
        return {"command": spec.command, "args": spec.args, "timeout": 600000}
    return {"command": spec.command, "args": spec.args}


def _section_key(fmt: str) -> str:
    return {"vscode": "servers", "opencode": "mcp"}.get(fmt, "mcpServers")


def _codex_table(entry: dict):
    tbl = tomlkit.table()
    for k, v in entry.items():
        tbl.add(k, v)
    tbl.add(tomlkit.nl())
    return tbl


def _own_settings(entry: object, ours: dict) -> dict:
    """What the user added to the server's entry (environment, tool approvals, timeouts); installing again keeps it."""
    if not isinstance(entry, dict):
        return {}
    return {k: v for k, v in entry.items() if k not in ("type", "command", "args", "enabled", "url") and v not in ({}, ours.get(k))}


def _written(own: dict) -> str:
    return f"written (kept your {', '.join(own)})" if own else "written"


def snippet(t: Target, spec: Launch) -> str:
    if t.fmt == "codex":
        doc = tomlkit.document()
        doc.add("mcp_servers", {NAME: _codex_table(entry_for(t.fmt, spec))})
        return tomlkit.dumps(doc)
    return json.dumps({_section_key(t.fmt): {NAME: entry_for(t.fmt, spec)}}, indent=2)


def _backup(path: Path) -> None:
    bak = path.with_name(path.name + ".bak-solidworks-mcp")
    if path.exists() and not bak.exists():
        shutil.copyfile(path, bak)


def _read(path: Path) -> str:
    """The text of a configuration file; some editors on Windows put a byte order mark in front."""
    return path.read_text(encoding="utf-8-sig") if path.exists() else ""


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp-solidworks-mcp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _load_json(path: Path) -> dict:
    text = _read(path)
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(f"{path} is not plain JSON ({e}); add the snippet by hand") from None
    if not isinstance(data, dict):
        raise ValueError(f"{path} does not hold a JSON object; add the snippet by hand")
    return data


def apply(t: Target, spec: Launch, remove: bool = False) -> str:
    entry, own = entry_for(t.fmt, spec), {}
    if t.fmt == "claude-code":
        cli = shutil.which("claude")
        there = (_load_json(t.path).get("mcpServers") or {}).get(NAME)
        if remove and there is None:
            return "not present"
        own = _own_settings(there, entry)
        env = [x for k, v in (own.get("env") or {}).items() for x in ("--env", f"{k}={v}")]
        if cli:
            _backup(t.path)
            kw = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace", "timeout": 60}
            gone = subprocess.run([cli, "mcp", "remove", "--scope", "user", NAME], **kw)
            if remove and gone.returncode == 0:
                return "removed (claude mcp remove)"
            if not remove:
                r = subprocess.run([cli, "mcp", "add", "--scope", "user", NAME, *env, "--", *spec.argv], **kw)
                if r.returncode == 0:
                    return "added (claude mcp add --scope user)"
        # Fall back to editing ~/.claude.json directly.
    if t.fmt == "codex":
        try:
            doc = tomlkit.parse(_read(t.path))
        except tomlkit.exceptions.ParseError as e:
            raise ValueError(f"{t.path} is not valid TOML ({e}); add the snippet by hand") from None
        servers = doc.get("mcp_servers")
        before = servers.unwrap() if servers is not None else {}
        own = _own_settings(before.get(NAME), entry)
        others = {k: v for k, v in before.items() if k != NAME}
        if remove:
            if servers is None or NAME not in servers:
                return "not present"
            del servers[NAME]
        else:
            if servers is None:
                servers = tomlkit.table(is_super_table=True)
                doc.add("mcp_servers", servers)
            if NAME in servers:  # replacing an entry that is split over the file takes the tables after it along
                del servers[NAME]
            servers[NAME] = _codex_table({**entry, **own})
        text = tomlkit.dumps(doc)
        kept = tomlkit.parse(text).get("mcp_servers")
        if {k: v for k, v in (kept.unwrap() if kept is not None else {}).items() if k != NAME} != others:
            raise ValueError(f"{t.path} is laid out in a way that would lose another server's entry; add the snippet by hand")
        _backup(t.path)
        _atomic_write(t.path, text)
        return "removed" if remove else _written(own)

    data = _load_json(t.path)
    key = _section_key(t.fmt)
    if data.get(key) is None:
        data[key] = {}
    section = data[key]
    if not isinstance(section, dict):
        raise ValueError(f"'{key}' in {t.path} is not a JSON object; add the snippet by hand")
    own = own or _own_settings(section.get(NAME), entry)
    if remove:
        if NAME not in section:
            return "not present"
        del section[NAME]
    else:
        section[NAME] = {**entry, **own}
    if t.fmt == "opencode":
        data.setdefault("$schema", "https://opencode.ai/config.json")
    _backup(t.path)
    _atomic_write(t.path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return "removed" if remove else _written(own)


def run_install(clients: list[str] | None, server_args: list[str], dry_run: bool, remove: bool, force: bool) -> int:
    found = targets()
    if clients:
        unknown = set(clients) - {t.key for t in found}
        if unknown:
            print(f"Unknown client(s): {', '.join(sorted(unknown))}. Known: {', '.join(t.key for t in found)}")
            return 2
        chosen = [t for t in found if t.key in clients]
        if not force:
            missing = [t.key for t in chosen if not (t.marker.exists() or t.path.exists())]
            if missing:
                print(f"Not detected: {', '.join(missing)} (configuring anyway because they were named).")
    else:
        chosen = [t for t in found if t.marker.exists() or t.path.exists()]
    if not chosen:
        print("No MCP clients detected. Use --client <name> to configure one explicitly, or `solidworks-mcp config`.")
        return 1
    spec = launch(server_args)
    rc = 0
    for t in chosen:
        if dry_run and remove:
            print(f"- {t.describe()}: would remove '{NAME}' if it is there")
            continue
        if dry_run:
            print(f"\n# {t.describe()}\n{snippet(t, spec)}")
            continue
        try:
            print(f"{'-' if remove else '+'} {t.describe()}: {apply(t, spec, remove)}")
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            rc = 1
            print(f"! {t.describe()}: {e}\n{snippet(t, spec)}")
    if not dry_run and not remove:
        print(f"\nRestart the client(s) to load the '{NAME}' server.")
    return rc


def print_config(client: str | None, server_args: list[str]) -> None:
    spec = launch(server_args)
    for t in targets():
        if client and t.key != client:
            continue
        print(f"# {t.label}  ({t.path})\n{snippet(t, spec)}\n")
    if not client or client == "claude-code":
        print("# Claude Code (command line)\nclaude mcp add --scope user " + NAME + " -- " + " ".join(f'"{a}"' if " " in a else a for a in spec.argv))
