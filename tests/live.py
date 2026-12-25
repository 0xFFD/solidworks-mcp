"""What the tests against a real SolidWorks share: a client that talks to the server over stdio as MCP clients do.

    from live import Session, needs_solidworks, run

    pytestmark = pytest.mark.integration
    needs_solidworks()

    def test_something(tmp_path):
        async def body(c: Session):
            await c.call("new_document", kind="part")
            ...
        run(tmp_path, body)
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest


def _solidworks_installed() -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    try:
        winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"SldWorks.Application\CLSID").Close()
        return True
    except OSError:
        return False


def needs_solidworks() -> None:
    """Skip the calling test module where SolidWorks is not installed."""
    if not _solidworks_installed():
        pytest.skip("SolidWorks is not installed", allow_module_level=True)


class Session:
    def __init__(self, s):
        self.s = s

    async def call(self, name: str, /, **args):
        res = await self.s.call_tool(name, args, read_timeout_seconds=600)
        text = " ".join(c.text for c in res.content if getattr(c, "type", "") == "text")
        if res.is_error:
            raise AssertionError(f"{name}({args}) failed: {text}")
        images = [c for c in res.content if getattr(c, "type", "") == "image"]
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = text
        return (data, images) if images else data

    async def fails(self, name: str, /, **args) -> str:
        res = await self.s.call_tool(name, args, read_timeout_seconds=600)
        assert res.is_error, f"{name} should have failed"
        return " ".join(c.text for c in res.content if getattr(c, "type", "") == "text")


def run(workspace: Path, body, *server_args: str):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def main():
        params = StdioServerParameters(command=sys.executable, args=["-m", "solidworks_mcp", "serve", "--workspace", str(workspace), *server_args])
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                await body(Session(s))

    asyncio.run(main())
