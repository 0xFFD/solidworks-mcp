"""The name of an object that is a feature in the tree as well, read and set through IFeature itself.

An annotation view is an IFeature, but its IDispatch answers for IAnnotationView whichever interface was asked for: the
number that means Name there is the annotation count here. The interface pointer is the right one, so its Name is
called directly, at the place in its table of methods that SolidWorks' type library gives.
"""

from __future__ import annotations

import ctypes
import re
from typing import Any

from .com import SLDWORKS_TLB, SW
from .errors import SwError

_POINTER = re.compile(r"obj at 0x([0-9A-Fa-f]+)")
_offsets: tuple[int, int] | None = None  # of Name in IFeature, to read and to write; found once per server
_NO_NAMES = "SolidWorks does not give the names of annotation views in the way this server knows, so they cannot be named from here."


def _slots() -> tuple[int, int]:
    """Where IFeature keeps the functions that read and write Name, from the type library of the running version."""
    global _offsets
    if _offsets is None:
        import pythoncom

        lib = pythoncom.LoadRegTypeLib(SLDWORKS_TLB, SW._mod.MajorVersion, SW._mod.MinorVersion, 0)
        info = lib.GetTypeInfoOfGuid(SW._mod.IFeature.CLSID)
        attr = info.GetTypeAttr()
        if attr.typekind == pythoncom.TKIND_DISPATCH:  # the dispatch side of a dual interface; its table is described at -1
            info = info.GetRefTypeInfo(info.GetRefTypeOfImplType(-1))
            attr = info.GetTypeAttr()
        found = {}
        for i in range(attr.cFuncs):
            f = info.GetFuncDesc(i)
            if info.GetNames(f.memid)[0] == "Name":
                found[f.invkind] = f.oVft
        try:
            _offsets = found[pythoncom.INVOKE_PROPERTYGET], found[pythoncom.INVOKE_PROPERTYPUT]
        except KeyError:
            raise SwError(_NO_NAMES) from None
    return _offsets


def _interface(obj: Any) -> tuple[Any, int]:
    """The IFeature of an object, to be kept while its address is used, and the address."""
    import pythoncom

    raw = getattr(obj, "_oleobj_", obj).QueryInterface(SW._mod.IFeature.CLSID, pythoncom.IID_IDispatch)
    at = _POINTER.search(repr(raw))  # the only way pywin32 tells it
    if at is None:
        raise SwError(_NO_NAMES)
    return raw, int(at.group(1), 16)


def _function(pointer: int, offset: int, argument: Any) -> Any:
    table = ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p))[0]
    return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, argument)(ctypes.cast(table + offset, ctypes.POINTER(ctypes.c_void_p))[0])


def _strings() -> Any:
    ole = ctypes.WinDLL("oleaut32")
    ole.SysAllocStringLen.restype = ctypes.c_void_p
    ole.SysAllocStringLen.argtypes = [ctypes.c_wchar_p, ctypes.c_uint]
    ole.SysFreeString.restype = None
    ole.SysFreeString.argtypes = [ctypes.c_void_p]
    ole.SysStringLen.restype = ctypes.c_uint
    ole.SysStringLen.argtypes = [ctypes.c_void_p]
    return ole


def _read(obj: Any) -> str:
    ole, text = _strings(), ctypes.c_void_p()
    raw, pointer = _interface(obj)
    hr = _function(pointer, _slots()[0], ctypes.POINTER(ctypes.c_void_p))(pointer, ctypes.byref(text))
    try:
        if hr < 0:
            raise SwError(f"SolidWorks does not give the name ({hr & 0xFFFFFFFF:#010x}).")
        return ctypes.wstring_at(text.value, ole.SysStringLen(text)) if text.value else ""
    finally:
        ole.SysFreeString(text)
        del raw


def _write(obj: Any, name: str) -> None:
    ole = _strings()
    raw, pointer = _interface(obj)
    text = ole.SysAllocStringLen(name, len(name.encode("utf-16-le")) // 2)
    try:
        hr = _function(pointer, _slots()[1], ctypes.c_void_p)(pointer, text)
    finally:
        ole.SysFreeString(text)
        del raw
    if hr < 0:
        raise SwError(f"SolidWorks refused the name '{name}' ({hr & 0xFFFFFFFF:#010x}).")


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
