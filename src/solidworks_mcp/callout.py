"""The sizes written inside a hole callout, and the tolerances on them.

IDisplayDimension.GetHoleCalloutVariables gives objects with two interfaces: ICalloutVariable (name, tolerance) and one for
the value (ICalloutLengthVariable for a length). Both are read and set through vtable.Interface, which says why.
"""

from __future__ import annotations

from typing import Any

from .com import SW, const_name
from .errors import SwError
from .vtable import Interface


class Size:
    """A length or an angle written in a hole callout."""

    def __init__(self, obj: Any, name: str, angle: bool, of: Any, what: int):
        self.name, self.angle, self.what = name, angle, what  # what: swCalloutVariable_e, or a number of its own in the text of a DimXpert hole
        self._of = of  # its dimension, held: SolidWorks was seen to throw (0x80010105) when a size was set without it
        self._face = Interface(obj, "ICalloutVariable")
        self._number = Interface(obj, "ICalloutAngleVariable" if angle else "ICalloutLengthVariable")
        self.value = self._number.number("Angle" if angle else "Length")  # radians, metres

    def tolerance(self) -> tuple[int, float, float, str, str]:
        """swTolType_e, lower and upper deviation (metres, radians), hole and shaft fit."""
        f = self._face
        return f.integer("ToleranceType"), f.number("ToleranceMin"), f.number("ToleranceMax"), f.text("HoleFit"), f.text("ShaftFit")

    def set_tolerance(self, kind: int, limits: tuple[float, float] | None, fits: tuple[str, str] | None) -> None:
        f = self._face
        f.put("ToleranceType", int(kind))
        for name, fit in zip(("HoleFit", "ShaftFit"), fits or ()):
            f.put(name, fit)
        if limits:  # last: SolidWorks sets them to 0 when a fit is written, be it an empty one
            f.put("ToleranceMin", float(limits[0]))
            f.put("ToleranceMax", float(limits[1]))

    def places(self) -> tuple[int, int]:
        """The decimals of a length and of its tolerance, as numbers or as in swDimensionPrecisionSettings_e."""
        return self._number.integer("Precision"), self._number.integer("TolerancePrecision")

    def set_places(self, size: int, tolerance: int) -> None:
        for name, now, places in zip(("Precision", "TolerancePrecision"), self.places(), (size, tolerance)):
            if places != now:
                self._number.put(name, places)


def sizes(dd: Any) -> list[Size]:
    """The lengths and angles of a hole callout (IDisplayDimension), in the order SolidWorks lists them."""
    C = SW.C
    out: list[Size] = []
    for obj in dd.GetHoleCalloutVariables() or []:
        face = Interface(obj, "ICalloutVariable")
        kind = face.integer("Type")
        if kind in (C.swCalloutVariableType_Length, C.swCalloutVariableType_Angle):
            what = face.integer("VariableType")
            name = const_name("swCalloutVariable_", what).removeprefix("AH_")
            out.append(Size(obj, name.replace("_", " ").lower(), kind == C.swCalloutVariableType_Angle, dd, what))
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
