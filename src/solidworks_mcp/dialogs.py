"""Notice when SolidWorks waits at a message box.

A modal dialog in SolidWorks (a prompt, a warning, a failed start) keeps the API call that raised it from
returning, and with it the one COM thread: the agent would wait until its client gives up, without learning why.
The windows of the SolidWorks process can be read from outside COM, so a call that takes long is checked for a
dialog that is waiting for an answer, and the agent is told what it says.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

PROCESS = "sldworks.exe"
IDLE = 0.25  # of one processor: a rebuild or import that shows a progress box with a Cancel button is busier than this


@dataclass
class Dialog:
    hwnd: int
    pid: int
    title: str
    text: str = ""
    buttons: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        said = f"'{self.title}'" + (f": {self.text}" if self.text else "")
        return said + (f" [{' / '.join(self.buttons)}]" if self.buttons else "")


def waiting_dialogs(process: str = PROCESS) -> list[Dialog]:
    """Visible modal dialogs of a program: windows that take input while the window that owns them does not, and
    message boxes without an owner (SolidWorks shows these before it has a window)."""
    import win32con
    import win32gui
    import win32process

    out: list[Dialog] = []
    names: dict[int, str] = {}

    def visit(hwnd: int, _: Any) -> bool:
        try:
            if not (win32gui.IsWindowVisible(hwnd) and win32gui.IsWindowEnabled(hwnd)):
                return True
            pid = win32process.GetWindowThreadProcessId(hwnd)[1]
            if names.setdefault(pid, _process_name(pid)) != process:
                return True
            owner = win32gui.GetWindow(hwnd, win32con.GW_OWNER)
            if owner and win32gui.IsWindowEnabled(owner):
                return True  # a tool window or task pane
            if not owner and win32gui.GetClassName(hwnd) != "#32770":
                return True  # a main window
            out.append(_read(hwnd, pid))
        except win32gui.error:  # closed while it was being read
            pass
        return True

    win32gui.EnumWindows(visit, None)
    return out


def _read(hwnd: int, pid: int) -> Dialog:
    import win32gui

    d = Dialog(hwnd, pid, win32gui.GetWindowText(hwnd).strip())
    texts: list[str] = []

    def child(h: int, _: Any) -> bool:
        if win32gui.IsWindowVisible(h):
            cls, text = win32gui.GetClassName(h), win32gui.GetWindowText(h).strip()
            if cls == "Button" and text:
                d.buttons.append(text.replace("&", ""))
            elif cls in ("Static", "Edit") and text:
                texts.append(" ".join(text.split()))
            elif cls == "DirectUIHWND":
                texts.extend(_task_dialog_text(h))
        return True

    try:
        win32gui.EnumChildWindows(hwnd, child, None)
    except win32gui.error:
        pass
    d.text = " ".join(t for t in texts if t not in d.buttons and t != d.title)[:600]
    return d


_ACCESSIBLE = "{618736E0-3C3D-11CF-810C-00AA00389B71}"  # IAccessible, and its members used here
_ACC_NAME, _ACC_CHILD, _ACC_CHILD_COUNT = -5003, -5002, -5001


def _task_dialog_text(hwnd: int) -> list[str]:
    """The texts of a Windows task dialog, which SolidWorks uses for its messages. They are drawn, not windows, so
    they are read as a screen reader does."""
    import ctypes

    import pythoncom
    import pywintypes

    pythoncom.CoInitialize()  # this is not the COM thread; that one is waiting for the dialog
    out: list[str] = []
    try:
        iid = (ctypes.c_byte * 16).from_buffer_copy(bytes(pywintypes.IID(_ACCESSIBLE)))
        ptr = ctypes.c_void_p()
        ctypes.oledll.oleacc.AccessibleObjectFromWindow(hwnd, 0xFFFFFFFC, iid, ctypes.byref(ptr))  # OBJID_CLIENT
        root = pythoncom.ObjectFromAddress(ptr.value, pythoncom.IID_IDispatch)

        def get(obj: Any, member: int, *args: Any) -> Any:
            return obj.Invoke(member, 0, pythoncom.DISPATCH_PROPERTYGET, True, *args)

        for i in range(1, get(root, _ACC_CHILD_COUNT) + 1):
            try:
                name = str(get(get(root, _ACC_CHILD, i), _ACC_NAME, 0) or "")
            except (pywintypes.com_error, AttributeError):
                continue
            if name.strip() and not name.endswith("Icon"):
                out.append(" ".join(name.split()))
    except (OSError, pywintypes.com_error):
        pass
    return out


def _process_name(pid: int) -> str:
    import pywintypes
    import win32api
    import win32con
    import win32process

    try:
        h = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        try:
            return win32process.GetModuleFileNameEx(h, 0).replace("/", "\\").rsplit("\\", 1)[-1].lower()
        finally:
            h.Close()
    except pywintypes.error:
        return ""


def cpu_seconds(pid: int) -> float:
    """Processor time a process has used so far; -1 when it cannot be read."""
    import pywintypes
    import win32api
    import win32con
    import win32process

    try:
        h = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        try:
            t = win32process.GetProcessTimes(h)
            return (t["KernelTime"] + t["UserTime"]) / 1e7
        finally:
            h.Close()
    except pywintypes.error:
        return -1.0


class Watch:
    """Tells when one dialog has been waiting for `patience` seconds with SolidWorks idle behind it."""

    def __init__(self, patience: float, dialogs=waiting_dialogs, cpu=cpu_seconds, clock=time.monotonic):
        self.patience, self._dialogs, self._cpu, self._clock = patience, dialogs, cpu, clock
        self._since: dict[int, tuple[float, float]] = {}  # window -> (first seen, processor time then)

    def look(self) -> Dialog | None:
        now = self._clock()
        seen = {d.hwnd: d for d in self._dialogs()}
        self._since = {h: v for h, v in self._since.items() if h in seen}
        for h, d in seen.items():
            cpu = self._cpu(d.pid)
            t0, cpu0 = self._since.setdefault(h, (now, cpu))
            if now - t0 < self.patience:
                continue
            if cpu - cpu0 <= IDLE * (now - t0):
                return d
            self._since[h] = (now, cpu)  # busy behind it: progress, not a question
        return None
