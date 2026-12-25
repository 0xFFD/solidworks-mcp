"""Properties and simple methods of a SolidWorks object used at their place in its table of methods.

Some objects have two interfaces, but their IDispatch answers for one of them whichever was asked for. An annotation view is
an IFeature as well, and the number that means Name there is the annotation count of the view; the sizes in a hole callout
answer 'Member not found' to ICalloutVariable, and the frame rate of Basic Motion reads as its geometric accuracy. The interface
pointers are the right ones, so their functions are called directly, at the places that SolidWorks' type library gives.
"""

from __future__ import annotations

import ctypes
import functools
import re
from typing import Any

from .com import SLDWORKS_TLB, SW
from .errors import SwError

_POINTER = re.compile(r"obj at 0x([0-9A-Fa-f]+)")
_METHOD, _GET, _PUT = 1, 2, 4  # INVOKE_FUNC, INVOKE_PROPERTYGET, INVOKE_PROPERTYPUT
_NO_NAMES = "SolidWorks does not give the names of annotation views in the way this server knows, so they cannot be named from here."


@functools.lru_cache(maxsize=8)
def _slots(iface: str) -> dict[tuple[str, int], int]:
    """Where an interface keeps its functions: {(name, how it is called): offset}, from the type library of the running version."""
    import pythoncom

    mod = SW._module_for(iface)
    lib = pythoncom.LoadRegTypeLib(SLDWORKS_TLB if mod is SW._mod else mod.CLSID, mod.MajorVersion, mod.MinorVersion, 0)
    info = lib.GetTypeInfoOfGuid(getattr(mod, iface).CLSID)
    if info.GetTypeAttr().typekind == pythoncom.TKIND_DISPATCH:  # the dispatch side of a dual interface; its table is described at -1
        info = info.GetRefTypeInfo(info.GetRefTypeOfImplType(-1))
    functions = [info.GetFuncDesc(i) for i in range(info.GetTypeAttr().cFuncs)]
    return {(info.GetNames(f.memid)[0], f.invkind): f.oVft for f in functions}


def _strings() -> Any:
    ole = ctypes.WinDLL("oleaut32")
    ole.SysAllocStringLen.restype, ole.SysAllocStringLen.argtypes = ctypes.c_void_p, [ctypes.c_wchar_p, ctypes.c_uint]
    ole.SysFreeString.restype, ole.SysFreeString.argtypes = None, [ctypes.c_void_p]
    ole.SysStringLen.restype, ole.SysStringLen.argtypes = ctypes.c_uint, [ctypes.c_void_p]
    return ole


class Interface:
    """One interface of an object, with its properties read and set by name."""

    def __init__(self, obj: Any, iface: str):
        import pythoncom

        self._name, self._slots = iface, _slots(iface)
        self._raw = getattr(obj, "_oleobj_", obj).QueryInterface(getattr(SW._module_for(iface), iface).CLSID, pythoncom.IID_IDispatch)  # kept while its address is used
        at = _POINTER.search(repr(self._raw))  # the only way pywin32 tells it
        if at is None:
            raise SwError(f"SolidWorks does not give {iface} in the way this server knows.")
        self._at = int(at.group(1), 16)

    def _call(self, name: str, kind: int, *arguments: tuple[Any, Any]) -> None:
        """Call a function with arguments that are given as (type, value)."""
        if (offset := self._slots.get((name, kind))) is None:
            raise SwError(f"This version of SolidWorks has no {self._name}.{name}.")
        table = ctypes.cast(self._at, ctypes.POINTER(ctypes.c_void_p))[0]
        function = ctypes.cast(table + offset, ctypes.POINTER(ctypes.c_void_p))[0]
        hr = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *(t for t, _ in arguments))(function)(self._at, *(v for _, v in arguments))
        if hr < 0:
            did = {_GET: "read", _PUT: "set"}.get(kind, "call")
            raise SwError(f"SolidWorks refused to {did} {self._name}.{name} ({hr & 0xFFFFFFFF:#010x}).")

    def _get(self, name: str, kind: Any) -> Any:
        got = kind()
        self._call(name, _GET, (ctypes.POINTER(kind), ctypes.byref(got)))
        return got.value

    def number(self, name: str) -> float:
        return self._get(name, ctypes.c_double)

    def integer(self, name: str) -> int:
        return self._get(name, ctypes.c_long)

    def text(self, name: str) -> str:
        at, ole = self._get(name, ctypes.c_void_p), _strings()
        try:
            return ctypes.wstring_at(at, ole.SysStringLen(at)) if at else ""
        finally:
            ole.SysFreeString(at)

    def ask(self, name: str, *numbers: int) -> int:
        """Call a method that takes whole numbers and answers with one, or with whether it was done."""
        got = ctypes.c_long()
        self._call(name, _METHOD, *((ctypes.c_long, n) for n in numbers), (ctypes.POINTER(ctypes.c_long), ctypes.byref(got)))
        return got.value

    def put(self, name: str, value: float | int | str) -> None:
        if isinstance(value, str):
            ole = _strings()
            text = ole.SysAllocStringLen(value, len(value.encode("utf-16-le")) // 2)
            try:
                self._call(name, _PUT, (ctypes.c_void_p, text))
            finally:
                ole.SysFreeString(text)
        else:
            self._call(name, _PUT, (ctypes.c_double if isinstance(value, float) else ctypes.c_long, value))


# ------------------------------------------------------------------------------- names of annotation views


def _read(obj: Any) -> str:
    return Interface(obj, "IFeature").text("Name")


def _write(obj: Any, name: str) -> None:
    Interface(obj, "IFeature").put("Name", name)


def check(feature: Any) -> None:
    """Refuse to go on when an ordinary feature's name does not read the same in this way as in the usual one."""
    f = SW.cast(feature, "IFeature")
    if _read(f) != f.Name:
        raise SwError(_NO_NAMES)


def names(objects: list[Any], feature: Any) -> list[str]:
    """The names of objects that are features too; `feature` is an ordinary one, to check the way with."""
    if objects:
        check(feature)
    return [_read(o) for o in objects]


def rename(obj: Any, name: str, feature: Any) -> None:
    """Give an object that is a feature too a name, and see that it has it."""
    check(feature)
    was = _read(obj)
    _write(obj, name)
    if (now := _read(obj)) != name:
        _write(obj, was)
        raise SwError(f"SolidWorks did not take the name '{name}': it reads '{now}'.")
