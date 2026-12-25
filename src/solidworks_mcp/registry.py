"""Shared runtime for tools: settings, path policy, audit, and the `tool` decorator.

Tool modules import from here (never from server.py), so they can be imported in any order. The
server collects everything registered here and adds it to the MCP server.
"""

from __future__ import annotations

import contextlib
import functools
import inspect
import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Image
from mcp_types import ToolAnnotations

from .audit import AuditLog
from .com import BUSY, SW, Waiting, is_busy, low_memory, on_com
from .com import configure as configure_com
from .config import Settings
from .errors import SwError

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITES = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

# (wrapper, annotations) for every tool, in definition order
TOOLS: list[tuple[Callable[..., Any], ToolAnnotations]] = []


class App:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.audit = AuditLog(settings.audit_path)
        self._releasing = False
        configure_com(settings.launch, settings.visible)

    def path(self, value: str, must_exist: bool = False, suffixes: tuple[str, ...] | None = None, overwrite: bool = True) -> Path:
        """Resolve a user path: relative paths land in the workspace, absolute paths must be inside an allowed root.

        `must_exist` is for files to read. Otherwise the path is a file to write: its folder is created, and it may not
        be in the releases folder (see `releasing`) nor, with overwrite=False, an existing file."""
        p = self._inside(value)
        if suffixes and p.suffix.lower() not in suffixes:
            raise SwError(f"{p.name}: expected one of {', '.join(suffixes)}.")
        if must_exist:
            if not p.exists():
                raise SwError(f"{p} does not exist.")
            return p
        if p.is_dir():
            raise SwError(f"{p} is a folder; give a file name.")
        releases = self.settings.releases.resolve()
        if not self._releasing and (p == releases or releases in p.parents):
            raise SwError(f"{p} is in the releases folder, which only the release tool writes: what was issued stays as it was issued. Choose another folder.")
        if not overwrite and p.exists():
            raise SwError(f"{p} already exists. Choose another name, or pass overwrite=true to replace it.")
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def _inside(self, value: str) -> Path:
        text = (value or "").strip().strip('"').strip()
        if not text:
            raise SwError("A file path is required.")
        p = Path(plain_path(text)).expanduser()
        if not p.is_absolute():
            p = self.settings.workspace / p
        p = Path(os.path.abspath(p))
        roots = self.settings.roots
        given = [self.settings.workspace, *self.settings.extra_roots]  # as written: a mapped drive resolves to its share
        within = lambda q, folders: any(q == r or r in q.parents for r in folders)
        # Looking a network path up contacts (and signs in to) the server it names, so an unlisted one is refused unseen.
        if not is_network_path(p) or within(p, roots + given):
            p = p.resolve()
            if within(p, roots):
                return p
        raise SwError(f"{p} is outside the allowed folders ({', '.join(str(r) for r in roots)}). Start the server with --root to allow another folder.")

    @contextlib.contextmanager
    def releasing(self) -> Iterator[None]:
        """Lets the release tool write in the releases folder."""
        self._releasing = True
        try:
            yield
        finally:
            self._releasing = False


def plain_path(text: str) -> str:
    r"""A path without the \\?\ prefix, which only switches off Windows' own path handling."""
    for prefix, plain in (("\\\\?\\UNC\\", "\\\\"), ("\\\\?\\", "")):
        if text.upper().startswith(prefix):
            return plain + text[len(prefix):]
    return text


def is_network_path(path: str | Path) -> bool:
    r"""Whether a path names a server (\\server\share) or a device (\\.\pipe\...)."""
    return plain_path(str(path)).replace("/", "\\").startswith("\\\\")


APP: App | None = None


def app() -> App:
    global APP
    if APP is None:
        APP = App(Settings.from_env())
    return APP


def configure(settings: Settings) -> App:
    global APP
    settings.workspace.mkdir(parents=True, exist_ok=True)
    APP = App(settings)
    return APP


def encode(result: Any) -> Any:
    """One compact JSON text block per result (images pass through)."""
    if isinstance(result, Image):
        return result
    if isinstance(result, list) and any(isinstance(x, Image) for x in result):
        return [x if isinstance(x, Image) else encode(x) for x in result]
    if isinstance(result, str):
        return result
    return json.dumps(result, ensure_ascii=False, default=str)


def _active_title() -> str | None:
    try:
        doc = SW._app.ActiveDoc if SW._app is not None else None  # not SW.app, which would start SolidWorks again after a crash
        if doc is None:
            return None
        doc = SW.cast(doc, "IModelDoc2")
        return doc.GetPathName() or doc.GetTitle()
    except Exception:
        return None


# what COM reports when SolidWorks is gone, and when it failed inside the call
_GONE = {0x800706BA, 0x800706BE, 0x80010007, 0x80010012, 0x80010108}  # server unavailable, call failed, server died (twice), disconnected
_FAULT = 0x80010105  # RPC_E_SERVERFAULT; a fault inside SolidWorks can also come back as one of the above


def _com_message(e: Exception, running: bool) -> str:
    if is_busy(e):
        return BUSY
    try:
        hr, msg, exc, _ = e.args
        code = hr & 0xFFFFFFFF
        if (code in _GONE or code == _FAULT) and running:
            return ("SolidWorks failed inside this call but is still running. The operation may be partly done: check the model "
                    "(list_features, screenshot), undo what should not be there, and do not repeat the same call.")
        if code in _GONE:
            return ("SolidWorks closed or crashed during the call. What was not saved is lost; the next call connects to "
                    "SolidWorks again (sw_info shows what is open), then reopen the saved files with open_document.")
        if exc and exc[2]:
            msg = f"{msg}: {exc[2]}"
        return f"SolidWorks COM error {hr & 0xFFFFFFFF:#010x} ({msg}). The operation was not completed."
    except Exception:
        return f"SolidWorks COM error: {e}"


def _explain(name: str, e: BaseException, running: bool | None = None) -> str:
    """What to tell the agent about an error; `running` says whether the SolidWorks session it came from still answers.
    A tool that explains an error of its own (on the COM thread) leaves it out."""
    import pywintypes

    if isinstance(e, SwError):
        return str(e)
    if isinstance(e, pywintypes.com_error):
        return _com_message(e, SW.session() is not None if running is None else running)
    return f"Internal error in {name}: {type(e).__name__}: {e}"


def _with_memory(result: Any) -> Any:
    """A result with a warning added when Windows is nearly out of memory."""
    low = low_memory()
    if low is None:
        return result
    if isinstance(result, dict):
        return {**result, "memory_warning": low}
    if isinstance(result, list) and any(isinstance(x, Image) for x in result):
        return [*result, low]
    return result


def _auditable(result: Any) -> Any:
    if isinstance(result, Image):
        return None
    if isinstance(result, list):
        return [x for x in result if not isinstance(x, Image)]
    return result


def tool(annotations: ToolAnnotations, changes: Callable[[dict[str, Any]], bool] | None = None):
    """Register a tool. Each call runs on the COM thread, is written to the audit log, and is refused in read-only mode
    when it changes the model or files: always, unless the tool is annotated read-only, or as `changes` says from the
    call's arguments (defaults filled in) for a tool that can both look and change. The undecorated function is returned."""

    def deco(fn):
        sig = inspect.signature(fn)

        def writes(*args, **kwargs) -> bool:
            if changes is None:
                return not annotations.read_only_hint
            bound = sig.bind(*args, **kwargs)
            bound.apply_defaults()
            return changes(dict(bound.arguments))

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            a = app()
            call_args = dict(sig.bind_partial(*args, **kwargs).arguments)
            seen: dict[str, Any] = {}  # the active document when the call began and when it ended, and whether SolidWorks outlived an error

            def record(ok: bool, **what: Any) -> None:
                before = seen.get("document")
                a.audit.record(fn.__name__, call_args, ok, document=before, document_after=seen.get("after", before), **what)

            def refuse(err: str) -> SwError:
                record(False, error=err)
                return SwError(err)

            def job() -> Any:
                with SW.batch():
                    session = SW.session()
                    seen["document"] = _active_title()
                    try:
                        return fn(*args, **kwargs)
                    except Exception:  # looked at here, before a call that waits can start SolidWorks again
                        now = SW.session()
                        seen["running"] = now is not None and session in (None, now)
                        raise
                    finally:
                        seen["after"] = _active_title()

            def late(done: Any) -> None:
                """A call that had to be given up at a dialog has ended after all: that belongs in the log too."""
                e = done.exception()
                note = "finished after its dialog was answered"
                try:
                    if e is None:
                        record(True, result=_auditable(done.result()), note=note)
                    else:
                        record(False, error=_explain(fn.__name__, e, seen.get("running", False)), note=note)
                except OSError:
                    pass

            try:
                a.audit.check()
            except OSError as e:
                raise SwError(f"{fn.__name__} was not called: the audit log cannot be written ({e}).") from None
            if a.settings.read_only and writes(*args, **kwargs):
                how = " with these arguments" if changes is not None else ""
                raise refuse(f"{fn.__name__} changes the model or files{how}, but the server runs in read-only mode.")
            try:
                result = on_com(job)
            except Waiting as e:
                record(False, error=str(e))
                if e.running is not None:
                    e.running.add_done_callback(late)
                raise
            except Exception as e:  # noqa: BLE001 - report and audit unexpected failures instead of an empty error
                msg = _explain(fn.__name__, e, seen.get("running", False))
                low = low_memory()
                if low:
                    msg = f"{msg} {low}"
                record(False, error=msg)
                if isinstance(e, SwError) and not low:
                    raise
                raise SwError(msg) from e
            try:
                record(True, result=_auditable(result))
            except OSError as e:
                raise SwError(f"{fn.__name__} was carried out, but its audit record could not be written ({e}). Do not repeat it.") from None
            return encode(_with_memory(result))

        TOOLS.append((wrapper, annotations))
        return fn

    return deco
