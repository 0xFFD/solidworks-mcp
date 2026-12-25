"""SolidWorks COM access.

Every call into SolidWorks runs on one dedicated thread that owns the COM apartment, because COM
objects cannot be shared between threads. Interfaces are early bound from the type library of the
running SolidWorks version, so methods with many arguments (FeatureCut4 takes 27) work directly and
zero-argument methods are not mistaken for properties.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import math
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any, TypeVar

from .dialogs import Watch
from .errors import SwError

T = TypeVar("T")

SLDWORKS_TLB = "{83A33D31-27C5-11CE-BFD4-00400513BB57}"
SWCONST_TLB = "{4687F359-55D0-4CD3-B6CF-2EB42C11F989}"

MM = 0.001  # SolidWorks API lengths are metres
DEG = math.pi / 180.0

LOOK_EVERY = 5.0  # seconds between looks for a dialog while a call is running
DIALOG_PATIENCE = 20.0  # seconds a dialog may wait for its answer before the agent is told
STARTUP_TIMEOUT = 240.0  # seconds SolidWorks may take from its first answer until it has started
LOW_MEMORY = 2.0  # GB left in Windows below which results carry a warning
_BUSY = {0x80010001, 0x8001010A}  # RPC_E_CALL_REJECTED, RPC_E_SERVERCALL_RETRYLATER: what COM reports when SolidWorks refuses a call
BUSY = ("SolidWorks is busy and refused the call: a command or dialog is open in its window, or it is still working. Finish or "
        "close that and call again; if this call was already changing something, check the model first.")


def mm(v: float | None) -> float:
    return 0.0 if v is None else float(v) * MM


def to_mm(v: float) -> float:
    return round(float(v) / MM, 6)


def rad(v: float | None) -> float:
    return 0.0 if v is None else float(v) * DEG


def to_deg(v: float) -> float:
    return round(float(v) / DEG, 6)


def startup_environment(env: Mapping[str, str]) -> dict[str, str]:
    """The variables to add to the environment `env` so that SolidWorks can start from it.

    A SolidWorks started through COM inherits this process's environment, and an MCP client starts its servers with a
    short list of variables that has SystemRoot but not windir. Without windir .NET's WPF does not initialise, and
    SolidWorks stops while starting with 'Failed to load Microsoft .NET Framework.' and closes.
    """
    have = {k.lower(): v for k, v in env.items()}
    if have.get("windir"):
        return {}
    root = have.get("systemroot") or _windows_directory()
    return {"windir": root} if root else {}


def _windows_directory() -> str:
    import ctypes

    buf = ctypes.create_unicode_buffer(260)
    try:
        n = ctypes.windll.kernel32.GetSystemWindowsDirectoryW(buf, len(buf))
    except (AttributeError, OSError):  # not on Windows
        return ""
    return buf.value if 0 < n < len(buf) else ""


def is_busy(e: BaseException) -> bool:
    """Whether an error means that SolidWorks is there but does not take calls at the moment."""
    code = e.args[0] if e.args else None
    return isinstance(code, int) and code & 0xFFFFFFFF in _BUSY


def memory_left() -> float | None:
    """GB that Windows can still promise to programs: main memory plus the page file, less what is given out. Loading a
    file fails when it runs out, and SolidWorks can crash in its own warning about it. None when not on Windows."""
    import ctypes

    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32), *((n, ctypes.c_uint64) for n in (
            "total_physical", "free_physical", "commit_limit", "commit_left", "total_virtual", "free_virtual", "extended"))]

    status = Status()
    status.length = ctypes.sizeof(status)
    try:
        ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    except AttributeError:
        return None
    return status.commit_left / 2**30 if ok else None


def low_memory() -> str | None:
    """What to tell the agent when Windows is nearly out of memory."""
    left = memory_left()
    if left is None or left >= LOW_MEMORY:
        return None
    return (f"Windows has only {left:.1f} GB of memory left for all programs. SolidWorks fails to open files and can crash when "
            "it runs out: save the open documents now, then close documents or other programs, restart SolidWorks, or "
            "enlarge the page file.")


class Waiting(SwError):
    """SolidWorks is stuck at a dialog. `running` is the call that raised it, which goes on once the dialog is
    answered, or None when this call had not started and was withdrawn."""

    def __init__(self, message: str, running: concurrent.futures.Future | None = None):
        super().__init__(message)
        self.running = running


class _ComThread:
    """Single worker thread with COM initialised; all SolidWorks calls are funnelled through it."""

    def __init__(self) -> None:
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="sw-com", initializer=self._init)

    @staticmethod
    def _init() -> None:
        import os

        os.environ.update(startup_environment(os.environ))  # before COM starts: a SolidWorks it launches inherits this
        import pythoncom

        pythoncom.CoInitialize()

    def run(self, fn: Callable[[], T]) -> T:
        """Run fn on the COM thread and wait for it, but not for ever at a dialog that nobody answers."""
        if threading.current_thread().name.startswith("sw-com"):
            return fn()
        job = self._pool.submit(fn)
        watch = Watch(DIALOG_PATIENCE)
        while not concurrent.futures.wait([job], LOOK_EVERY).done:
            dialog = watch.look()
            if dialog is None:
                continue
            if job.cancel():
                raise Waiting(f"SolidWorks is still waiting at a dialog, {dialog}, so this call was not made. "
                              "Someone has to answer it in the SolidWorks window; then call again.")
            raise Waiting(f"SolidWorks is waiting at a dialog: {dialog}. Someone has to answer it in the SolidWorks window. "
                          "This call is still running and goes on after that, so check the model before repeating it.", job)
        return job.result()


COM = _ComThread()


class SolidWorks:
    """Lazily connected SolidWorks session. Use only from the COM thread."""

    def __init__(self, launch: bool = True, visible: bool = True):
        self.launch = launch
        self.visible = visible
        self._app: Any = None
        self._mod: Any = None
        self._extra: dict[str, Any] = {}
        self._C: Any = None
        self._batch = False  # inside batch()
        self._quick = False  # CommandInProgress is set on the running session

    # ------------------------------------------------------------------ connection

    @property
    def app(self) -> Any:
        if self._app is not None:
            try:
                self._app.RevisionNumber()
            except Exception as e:
                if is_busy(e):
                    raise
                self._app = None  # SolidWorks was closed; reconnect
        if self._app is None:
            self._quick = False
            self._connect()
        if self._batch and not self._quick:
            self._app.CommandInProgress = True
            self._quick = True
        return self._app

    def session(self) -> Any:
        """The connected session if it still answers, else None. Never starts SolidWorks."""
        try:
            self._app.RevisionNumber()
        except Exception as e:
            return self._app if is_busy(e) else None
        return self._app

    @contextlib.contextmanager
    def batch(self) -> Iterator[None]:
        """Tell SolidWorks that the API calls made inside belong together. It does its idle work after every single
        call from another process otherwise, which costs about 10 ms a call instead of 0.2 ms (a drawing takes
        thousands of calls). Nothing is sent, and SolidWorks is not started, until something inside uses it."""
        if self._batch:
            yield
            return
        self._batch = True
        try:
            yield
        finally:
            self._batch = False
            self._end_quick()

    def _end_quick(self) -> None:
        """Take CommandInProgress back. It counts, so one that a busy SolidWorks refused is remembered for the next time."""
        if self._quick:
            try:
                self._app.CommandInProgress = False
            except Exception as e:  # busy, or SolidWorks was closed or crashed meanwhile
                if is_busy(e):
                    return
            self._quick = False

    @contextlib.contextmanager
    def unbatched(self) -> Iterator[None]:
        """Inside batch(), for the few commands that need SolidWorks' idle work to finish."""
        batch, self._batch = self._batch, False
        self._end_quick()
        try:
            yield
        finally:
            self._batch = batch  # the next use of `app` goes on with the batch

    def _connect(self) -> None:
        import pythoncom
        import win32com.client as wc

        raw = None
        try:
            raw = wc.GetActiveObject("SldWorks.Application")
        except pythoncom.com_error:
            if not self.launch:
                raise SwError("SolidWorks is not running. Start it, or run the server without --no-launch.") from None
            try:
                raw = wc.Dispatch("SldWorks.Application")
            except pythoncom.com_error as e:
                raise SwError(f"Could not start SolidWorks through COM: {e}") from None
        try:
            rev = raw.RevisionNumber
            rev = rev() if callable(rev) else rev
        except AttributeError:  # a late-bound name cannot be looked up while SolidWorks refuses calls
            raise SwError(BUSY) from None
        major = _typelib_version(SLDWORKS_TLB, int(str(rev).split(".")[0]))
        self._mod = wc.gencache.EnsureModule(SLDWORKS_TLB, 0, major, 0)
        if self._mod is None:
            raise SwError("Could not load the SolidWorks type library (sldworks.tlb).")
        wc.gencache.EnsureModule(SWCONST_TLB, 0, _typelib_version(SWCONST_TLB, major), 0)
        self._C = wc.constants
        app = self.cast(raw, "ISldWorks")
        if self.visible and not app.Visible:
            app.Visible = True
        _wait_until_started(app)
        for _ in range(50):  # it counts: a server that was stopped during a call leaves it set, and SolidWorks without idle work
            if not app.CommandInProgress:
                break
            app.CommandInProgress = False
        self._app = app

    @property
    def C(self) -> Any:  # noqa: N802 - SolidWorks constants, e.g. SW.C.swDocPART
        if self._C is None:
            self.app  # noqa: B018 - connecting loads the constants type library
        return self._C

    def cast(self, obj: Any, iface: str) -> Any:
        """Wrap a COM object in the early-bound class for `iface` (e.g. 'IFace2')."""
        if obj is None:
            return None
        if self._mod is None:
            self.app  # noqa: B018 - connect and load the type library
        import pythoncom

        cls = getattr(self._module_for(iface), iface)
        if isinstance(obj, cls):
            return obj
        raw = getattr(obj, "_oleobj_", obj)
        # Ask the object for the interface itself (an ISketch is also an IFeature, a face is an IEntity, ...),
        # so the dispatch IDs used by the wrapper belong to that interface.
        try:
            raw = raw.QueryInterface(cls.CLSID, pythoncom.IID_IDispatch)
        except pythoncom.com_error:
            pass
        return cls(raw)

    def try_cast(self, obj: Any, iface: str) -> Any:
        """Like cast, but None when the object does not implement `iface` (to tell subtypes apart)."""
        import pythoncom

        cls = getattr(self._module_for(iface), iface)
        try:
            return cls(getattr(obj, "_oleobj_", obj).QueryInterface(cls.CLSID, pythoncom.IID_IDispatch))
        except pythoncom.com_error:
            return None

    def _module_for(self, iface: str) -> Any:
        if iface.startswith("IDimXpert"):
            return self._library("swdimxpert.tlb")
        if iface.startswith("IMotionStudy"):
            return self._library("swmotionstudy.tlb")
        return self._mod

    def _dimxpert(self) -> Any:
        return self._library("swdimxpert.tlb")

    def _library(self, name: str) -> Any:
        """A secondary SolidWorks type library (DimXpert, motion studies), loaded from the installation on first use."""
        if name not in self._extra:
            import os

            import pythoncom
            import win32com.client as wc

            path = os.path.join(self.app.GetExecutablePath(), name)  # the installation folder
            try:
                attr = pythoncom.LoadTypeLib(path).GetLibAttr()
            except pythoncom.com_error:
                raise SwError(f"The type library {name} was not found at {path}.") from None
            self._extra[name] = wc.gencache.EnsureModule(str(attr[0]), 0, attr[3], attr[4])
        return self._extra[name]

    def cast_all(self, objs: Any, iface: str) -> list[Any]:
        if not objs:
            return []
        return [self.cast(o, iface) for o in objs]

    def revision(self) -> str:
        return self.app.RevisionNumber()

    def version_label(self) -> str:
        major = int(self.revision().split(".")[0])
        return f"SOLIDWORKS {major + 1992}"

    # ------------------------------------------------------------------ documents

    def active(self, kind: str | None = None) -> Any:
        """Active document as IModelDoc2, optionally requiring 'part', 'assembly' or 'drawing'."""
        doc = self.app.ActiveDoc
        if doc is None:
            raise SwError("No document is open. Use new_document or open_document first.")
        doc = self.cast(doc, "IModelDoc2")
        if kind and doc_kind(doc) != kind:
            raise SwError(f"The active document '{doc.GetTitle()}' is a {doc_kind(doc)}, but this tool needs a {kind}.")
        return doc

    def activate(self, doc: Any) -> bool:
        """Make a document active by its path (two open files can share a title), or by title while unsaved. It is not
        rebuilt; the answer is whether SolidWorks says it needs to be."""
        doc = self.cast(doc, "IModelDoc2")
        name = doc.GetPathName() or doc.GetTitle()
        now = self.cast(self.app.ActiveDoc, "IModelDoc2")
        if now is not None and (now.GetPathName(), now.GetTitle()) == (doc.GetPathName(), doc.GetTitle()):
            return False  # asking for it by a title that an open file has as well (an import of that part) would switch to the file
        res = self.app.ActivateDoc3(name, False, self.C.swDontRebuildActiveDoc, 0)  # swUserDecision could put up a question
        err = res[1] if isinstance(res, tuple) else 0
        now = self.cast(self.app.ActiveDoc, "IModelDoc2")
        got = (now.GetPathName() or now.GetTitle()) if now is not None else None
        if got is None or got.lower() != name.lower():
            why = const_name("swActivateDocError_e", err) if err else "SolidWorks gave no reason"
            raise SwError(f"SolidWorks did not switch to {name} ({why}); the active document is {got or 'none'}.")
        return err == self.C.swDocNeedsRebuildWarning

    def rebuild(self, doc: Any) -> bool:
        """Rebuild what has changed in a document. SolidWorks can answer True and still leave the model needing a
        rebuild (seen on 2026 SP4.1 after a dimension is changed through the API: the value changes, the geometry
        does not); then a full rebuild is forced."""
        ok = bool(doc.EditRebuild3())
        try:
            stale = self.cast(doc.Extension, "IModelDocExtension").NeedsRebuild2 == self.C.swModelRebuildStatus_NonFrozenFeatureNeedsRebuild
        except Exception:
            stale = False
        return bool(doc.ForceRebuild3(False)) if stale else ok

    def part(self, doc: Any) -> Any:
        return self.cast(doc, "IPartDoc")

    def assembly(self, doc: Any) -> Any:
        return self.cast(doc, "IAssemblyDoc")

    def drawing(self, doc: Any) -> Any:
        return self.cast(doc, "IDrawingDoc")

    def math(self) -> Any:
        return self.cast(self.app.GetMathUtility(), "IMathUtility")


def _wait_until_started(app: Any) -> None:
    """SolidWorks answers API calls while it is still starting, also when its start has stopped at a message; what is
    done then is lost or fails later."""
    watch, until = Watch(DIALOG_PATIENCE), time.monotonic() + STARTUP_TIMEOUT
    while not app.StartupProcessCompleted:
        if dialog := watch.look():
            raise SwError(f"SolidWorks is starting and waits at a dialog: {dialog}. Someone has to answer it in the SolidWorks window; then call again.")
        if time.monotonic() > until:
            raise SwError(f"SolidWorks has not finished starting after {STARTUP_TIMEOUT:.0f} s. Look at its window, then call again.")
        time.sleep(0.5)


def _typelib_version(guid: str, wanted: int) -> int:
    """Major version of a registered type library: `wanted` if registered, else the newest one.

    SolidWorks registers its libraries as e.g. "22.0" (hex), which is major 34 for SOLIDWORKS 2026,
    matching the first field of RevisionNumber().
    """
    import winreg

    found: list[int] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"TypeLib\{guid}") as key:
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(key, i)
                except OSError:
                    break
                i += 1
                try:
                    found.append(int(name.split(".")[0], 16))
                except ValueError:
                    pass
    except OSError:
        raise SwError(f"SolidWorks type library {guid} is not registered. Repair the SolidWorks installation.") from None
    if wanted in found:
        return wanted
    if not found:
        raise SwError(f"SolidWorks type library {guid} has no registered versions.")
    return max(found)


def const_names(prefix: str, value: int, bitmask: bool = False) -> list[str]:
    """Names of SolidWorks constants starting with `prefix` that equal `value` (or are set in it)."""
    out = []
    for d in getattr(SW._C, "__dicts__", []):
        for name, v in d.items():
            if not name.startswith(prefix) or not isinstance(v, int):
                continue
            if (bitmask and v and value & v == v) or (not bitmask and v == value):
                out.append(name)
    return sorted(set(out))


def const_name(prefix: str, value: int) -> str:
    names = const_names(prefix, value)
    return names[0].removeprefix(prefix) if names else str(value)


def doc_kind(doc: Any) -> str:
    return {1: "part", 2: "assembly", 3: "drawing"}.get(doc.GetType(), "unknown")


SW = SolidWorks()


def configure(launch: bool, visible: bool) -> None:
    SW.launch = launch
    SW.visible = visible


def on_com(fn: Callable[[], T]) -> T:
    return COM.run(fn)
