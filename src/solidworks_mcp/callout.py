"""The sizes written inside a hole callout, and the tolerances on them.

IDisplayDimension.GetHoleCalloutVariables gives objects with two interfaces: ICalloutVariable (name, tolerance) and one for
the value (ICalloutLengthVariable for a length). Their IDispatch answers for the second whichever was asked for, and says
'Member not found' to the names of the first. The interface pointers are the right ones, so their methods are called directly,
at the places in the table of methods that SolidWorks' type library gives.
"""

from __future__ import annotations

import ctypes
import functools
import re
from typing import Any

from .com import SLDWORKS_TLB, SW, const_name
from .errors import SwError

_POINTER = re.compile(r"obj at 0x([0-9A-Fa-f]+)")


@functools.lru_cache(maxsize=8)
def _slots(iface: str) -> dict[tuple[str, int], int]:
    """Where an interface keeps its functions: {(name, how it is called): offset}, from the type library of the running version."""
    import pythoncom

    lib = pythoncom.LoadRegTypeLib(SLDWORKS_TLB, SW._mod.MajorVersion, SW._mod.MinorVersion, 0)
    info = lib.GetTypeInfoOfGuid(getattr(SW._mod, iface).CLSID)
    if info.GetTypeAttr().typekind == pythoncom.TKIND_DISPATCH:  # the dispatch side of a dual interface; its table is described at -1
        info = info.GetRefTypeInfo(info.GetRefTypeOfImplType(-1))
    functions = [info.GetFuncDesc(i) for i in range(info.GetTypeAttr().cFuncs)]
    return {(info.GetNames(f.memid)[0], f.invkind): f.oVft for f in functions}


def _strings() -> Any:
    ole = ctypes.WinDLL("oleaut32")
    ole.SysAllocStringLen.restype = ole.SysAllocString.restype = ctypes.c_void_p
    ole.SysAllocString.argtypes = [ctypes.c_wchar_p]
    ole.SysFreeString.restype, ole.SysFreeString.argtypes = None, [ctypes.c_void_p]
    return ole


class Face:
    """One interface of a callout variable, with its properties read and set by name."""

    def __init__(self, obj: Any, iface: str):
        import pythoncom

        self._iface = iface
        self._raw = getattr(obj, "_oleobj_", obj).QueryInterface(getattr(SW._mod, iface).CLSID, pythoncom.IID_IDispatch)  # kept while its address is used
        at = _POINTER.search(repr(self._raw))  # the only way pywin32 tells it
        if at is None:
            raise SwError("SolidWorks does not give the sizes of a hole callout in the way this server knows.")
        self._at = int(at.group(1), 16)

    def _call(self, name: str, kind: int, argument: Any, value: Any) -> None:
        table = ctypes.cast(self._at, ctypes.POINTER(ctypes.c_void_p))[0]
        function = ctypes.cast(table + _slots(self._iface)[name, kind], ctypes.POINTER(ctypes.c_void_p))[0]
        hr = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, argument)(function)(self._at, value)
        if hr < 0:
            raise SwError(f"SolidWorks refused {name} of a size in the hole callout ({hr & 0xFFFFFFFF:#010x}).")

    def _get(self, name: str, kind: Any) -> Any:
        got = kind()
        self._call(name, 2, ctypes.POINTER(kind), ctypes.byref(got))
        return got.value

    def number(self, name: str) -> float:
        return self._get(name, ctypes.c_double)

    def integer(self, name: str) -> int:
        return self._get(name, ctypes.c_long)

    def text(self, name: str) -> str:
        at = self._get(name, ctypes.c_void_p)
        try:
            return ctypes.wstring_at(at) if at else ""
        finally:
            _strings().SysFreeString(at)

    def put(self, name: str, value: float | int | str) -> None:
        if isinstance(value, str):
            ole = _strings()
            text = ole.SysAllocString(value)
            try:
                self._call(name, 4, ctypes.c_void_p, text)
            finally:
                ole.SysFreeString(text)
        else:
            self._call(name, 4, ctypes.c_double if isinstance(value, float) else ctypes.c_long, value)


class Size:
    """A length or an angle written in a hole callout."""

    def __init__(self, obj: Any, name: str, angle: bool):
        self.name, self.angle = name, angle
        self._face = Face(obj, "ICalloutVariable")
        self.value = Face(obj, "ICalloutAngleVariable" if angle else "ICalloutLengthVariable").number("Angle" if angle else "Length")  # radians, metres

    def tolerance(self) -> tuple[int, float, float, str, str]:
        """swTolType_e, lower and upper deviation (metres, radians), hole and shaft fit."""
        f = self._face
        return f.integer("ToleranceType"), f.number("ToleranceMin"), f.number("ToleranceMax"), f.text("HoleFit"), f.text("ShaftFit")

    def set_tolerance(self, kind: int, limits: tuple[float, float] | None, fits: tuple[str, str] | None) -> None:
        f = self._face
        f.put("ToleranceType", int(kind))
        if limits:
            f.put("ToleranceMin", float(limits[0]))
            f.put("ToleranceMax", float(limits[1]))
        for name, fit in zip(("HoleFit", "ShaftFit"), fits or ()):
            f.put(name, fit)


def sizes(dd: Any) -> list[Size]:
    """The lengths and angles of a hole callout (IDisplayDimension), in the order SolidWorks lists them."""
    C = SW.C
    out: list[Size] = []
    for obj in dd.GetHoleCalloutVariables() or []:
        face = Face(obj, "ICalloutVariable")
        kind = face.integer("Type")
        if kind in (C.swCalloutVariableType_Length, C.swCalloutVariableType_Angle):
            name = const_name("swCalloutVariable_", face.integer("VariableType")).removeprefix("AH_")
            out.append(Size(obj, name.replace("_", " ").lower(), kind == C.swCalloutVariableType_Angle))
    return out


def choose(names: list[str], wanted: str | None) -> int:
    """Which of the sizes a tolerance is for: the one named, by its whole name or a part of it that fits one only; the
    first diameter when none is named."""
    if wanted is None:
        found = [i for i, n in enumerate(names) if n.endswith("diameter")][:1]
    else:
        w = " ".join(wanted.lower().replace("_", " ").split())
        found = [i for i, n in enumerate(names) if n == w] or [i for i, n in enumerate(names) if w in n]
    if len(found) != 1:
        raise SwError(f"{'No' if not found else 'More than one'} size of this hole callout is {'a diameter' if wanted is None else repr(wanted)}. It has: {', '.join(names) or 'none that take a tolerance'}.")
    return found[0]
