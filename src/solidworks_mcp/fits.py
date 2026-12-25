"""ISO 286 fit classes (H7, g6): which ones there are, and their limit deviations at a size.

The numbers are the tables of ISO 286-1 in micrometres: the standard tolerances IT01 to IT18 (tables 1 and 5) and the
fundamental deviations of shafts and holes (tables 2 and 3), typed and compared with the edition of 1988, which is
public as IS 919 (Part 1):1993. SolidWorks takes any text as a fit class, so this is what finds a mistyped one before it
is on a drawing; SolidWorks' own table (fit.sldedb) agrees with these numbers but for two dozen single entries.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from typing import Any

from .errors import SwError

# upper ends of the size ranges in mm; a size on the border belongs to the range that ends there
_SIZES = (3, 6, 10, 18, 30, 50, 80, 120, 180, 250, 315, 400, 500, 630, 800, 1000, 1250, 1600, 2000, 2500, 3150)
_FINE = (3, 6, 10, 14, 18, 24, 30, 40, 50, 65, 80, 100, 120, 140, 160, 180, 200, 225, 250, 280, 315, 355, 400, 450, 500,
         560, 630, 710, 800, 900, 1000, 1120, 1250, 1400, 1600, 1800, 2000, 2240, 2500, 2800, 3150)


def _row(text: str) -> tuple[float | None, ...]:
    return tuple(None if v == "-" else float(v) for v in text.split())


# standard tolerances by grade, one number per range of _SIZES
_IT = {
    "01": _row("0.3 0.4 0.4 0.5 0.6 0.6 0.8 1 1.2 2 2.5 3 4"),
    "0": _row("0.5 0.6 0.6 0.8 1 1 1.2 1.5 2 3 4 5 6"),
    "1": _row("0.8 1 1 1.2 1.5 1.5 2 2.5 3.5 4.5 6 7 8 9 10 11 13 15 18 22 26"),
    "2": _row("1.2 1.5 1.5 2 2.5 2.5 3 4 5 7 8 9 10 11 13 15 18 21 25 30 36"),
    "3": _row("2 2.5 2.5 3 4 4 5 6 8 10 12 13 15 16 18 21 24 29 35 41 50"),
    "4": _row("3 4 4 5 6 7 8 10 12 14 16 18 20 22 25 28 33 39 46 55 68"),
    "5": _row("4 5 6 8 9 11 13 15 18 20 23 25 27 32 36 40 47 55 65 78 96"),
    "6": _row("6 8 9 11 13 16 19 22 25 29 32 36 40 44 50 56 66 78 92 110 135"),
    "7": _row("10 12 15 18 21 25 30 35 40 46 52 57 63 70 80 90 105 125 150 175 210"),
    "8": _row("14 18 22 27 33 39 46 54 63 72 81 89 97 110 125 140 165 195 230 280 330"),
    "9": _row("25 30 36 43 52 62 74 87 100 115 130 140 155 175 200 230 260 310 370 440 540"),
    "10": _row("40 48 58 70 84 100 120 140 160 185 210 230 250 280 320 360 420 500 600 700 860"),
    "11": _row("60 75 90 110 130 160 190 220 250 290 320 360 400 440 500 560 660 780 920 1100 1350"),
    "12": _row("100 120 150 180 210 250 300 350 400 460 520 570 630 700 800 900 1050 1250 1500 1750 2100"),
    "13": _row("140 180 220 270 330 390 460 540 630 720 810 890 970 1100 1250 1400 1650 1950 2300 2800 3300"),
    "14": _row("250 300 360 430 520 620 740 870 1000 1150 1300 1400 1550 1750 2000 2300 2600 3100 3700 4400 5400"),
    "15": _row("400 480 580 700 840 1000 1200 1400 1600 1850 2100 2300 2500 2800 3200 3600 4200 5000 6000 7000 8600"),
    "16": _row("600 750 900 1100 1300 1600 1900 2200 2500 2900 3200 3600 4000 4400 5000 5600 6600 7800 9200 11000 13500"),
    "17": _row("1000 1200 1500 1800 2100 2500 3000 3500 4000 4600 5200 5700 6300 7000 8000 9000 10500 12500 15000 17500 21000"),
    "18": _row("1400 1800 2200 2700 3300 3900 4600 5400 6300 7200 8100 8900 9700 11000 12500 14000 16500 19500 23000 28000 33000"),
}

# how far the nearer limit of a shaft lies from the nominal size, by letter, one number per range of _FINE:
# below it for a to g, above it for m to zc
_BELOW = {
    "a": _row("270 270 280 290 290 300 300 310 320 340 360 380 410 460 520 580 660 740 820 920 1050 1200 1350 1500 1650"),
    "b": _row("140 140 150 150 150 160 160 170 180 190 200 220 240 260 280 310 340 380 420 480 540 600 680 760 840"),
    "c": _row("60 70 80 95 95 110 110 120 130 140 150 170 180 200 210 230 240 260 280 300 330 360 400 440 480"),
    "cd": _row("34 46 56"),
    "d": _row("20 30 40 50 50 65 65 80 80 100 100 120 120 145 145 145 170 170 170 190 190 210 210 230 230 "
              "260 260 290 290 320 320 350 350 390 390 430 430 480 480 520 520"),
    "e": _row("14 20 25 32 32 40 40 50 50 60 60 72 72 85 85 85 100 100 100 110 110 125 125 135 135 "
              "145 145 160 160 170 170 195 195 220 220 240 240 260 260 290 290"),
    "ef": _row("10 14 18"),
    "f": _row("6 10 13 16 16 20 20 25 25 30 30 36 36 43 43 43 50 50 50 56 56 62 62 68 68 "
              "76 76 80 80 86 86 98 98 110 110 120 120 130 130 145 145"),
    "fg": _row("4 6 8"),
    "g": _row("2 4 5 6 6 7 7 9 9 10 10 12 12 14 14 14 15 15 15 17 17 18 18 20 20 "
              "22 22 24 24 26 26 28 28 30 30 32 32 34 34 38 38"),
    "h": _row("0 " * len(_FINE)),
}
_ABOVE = {
    "m": _row("2 4 6 7 7 8 8 9 9 11 11 13 13 15 15 15 17 17 17 20 20 21 21 23 23 "
              "26 26 30 30 34 34 40 40 48 48 58 58 68 68 76 76"),
    "n": _row("4 8 10 12 12 15 15 17 17 20 20 23 23 27 27 27 31 31 31 34 34 37 37 40 40 "
              "44 44 50 50 56 56 66 66 78 78 92 92 110 110 135 135"),
    "p": _row("6 12 15 18 18 22 22 26 26 32 32 37 37 43 43 43 50 50 50 56 56 62 62 68 68 "
              "78 78 88 88 100 100 120 120 140 140 170 170 195 195 240 240"),
    "r": _row("10 15 19 23 23 28 28 34 34 41 43 51 54 63 65 68 77 80 84 94 98 108 114 126 132 "
              "150 155 175 185 210 220 250 260 300 330 370 400 440 460 550 580"),
    "s": _row("14 19 23 28 28 35 35 43 43 53 59 71 79 92 100 108 122 130 140 158 170 190 208 232 252 "
              "280 310 340 380 430 470 520 580 640 720 820 920 1000 1100 1250 1400"),
    "t": _row("- - - - - - 41 48 54 66 75 91 104 122 134 146 166 180 196 218 240 268 294 330 360 "
              "400 450 500 560 620 680 780 840 960 1050 1200 1350 1500 1650 1900 2100"),
    "u": _row("18 23 28 33 33 41 48 60 70 87 102 124 144 170 190 210 236 258 284 315 350 390 435 490 540 "
              "600 660 740 840 940 1050 1150 1300 1450 1600 1850 2000 2300 2500 2900 3200"),
    "v": _row("- - - - 39 47 55 68 81 102 120 146 172 202 228 252 284 310 340 385 425 475 530 595 660"),
    "x": _row("20 28 34 40 45 54 64 80 97 122 146 178 210 248 280 310 350 385 425 475 525 590 660 740 820"),
    "y": _row("- - - - - 63 75 94 114 144 174 214 254 300 340 380 425 470 520 580 650 730 820 920 1000"),
    "z": _row("26 35 42 50 60 73 88 112 136 172 210 258 310 365 415 465 520 575 640 710 790 900 1000 1100 1250"),
    "za": _row("32 42 52 64 77 98 118 148 180 226 274 335 400 470 535 600 670 740 820 920 1000 1150 1300 1450 1600"),
    "zb": _row("40 50 67 90 108 136 160 200 242 300 360 445 525 620 700 780 880 960 1050 1200 1300 1500 1650 1850 2100"),
    "zc": _row("60 80 97 130 150 188 218 274 325 405 480 585 690 800 900 1000 1150 1250 1350 1550 1700 1900 2100 2400 2600"),
}
_K = _row("0 1 1 1 1 2 2 2 2 2 2 3 3 3 3 3 4 4 4 4 4 4 4 5 5")  # k4 to k7, up to 500 mm; 0 otherwise

# j and J have their nearer limit by grade, one number per range of _SIZES: how far j goes below and J above the nominal size
_J_BELOW = {5: _row("2 2 2 3 4 5 7 9 11 13 16 18 20"), 6: _row("2 2 2 3 4 5 7 9 11 13 16 18 20"),
            7: _row("4 4 5 6 8 10 12 15 18 21 26 28 32"), 8: _row("6")}
_J_ABOVE = {6: _row("2 5 5 6 8 10 13 16 18 22 25 29 33"), 7: _row("4 6 8 10 12 14 18 22 26 30 36 39 43"),
            8: _row("6 10 12 15 20 24 28 34 41 47 55 60 66")}

_LETTERS = (*_BELOW, "js", "j", "k", *_ABOVE)
_CLASS = re.compile(rf"({'|'.join(sorted(_LETTERS, key=len, reverse=True))})(01|0|1[0-8]|[1-9])", re.I)


def parse(text: str, hole: bool) -> tuple[str, str]:
    """The letter and grade of a fit class for a hole (H7) or a shaft (g6); an error says what is wrong with it."""
    what, example = ("hole", "H7") if hole else ("shaft", "g6")
    m = _CLASS.fullmatch(text)
    if m is None:
        letters = " ".join(c.upper() if hole else c for c in _LETTERS)
        raise SwError(f"'{text}' is not an ISO 286 class for a {what}, as {example} is: one of the letters {letters} and a grade 01, 0 or 1 to 18.")
    letter, grade = m.groups()
    if letter != (letter.upper() if hole else letter.lower()):
        kind = f"is a class for a {'shaft' if hole else 'hole'}" if letter in (letter.upper(), letter.lower()) else "mixes capital and small letters"
        raise SwError(f"'{text}' {kind}; a {what} has {'capital' if hole else 'small'} letters, as in {example}.")
    grades = _J_ABOVE if hole else _J_BELOW
    if letter.lower() == "j" and int(grade) not in grades:
        raise SwError(f"ISO 286 has {letter} with the grades {min(grades)} to {max(grades)} only, not {text}; "
                      f"{letter}{'S' if hole else 's'}{grade} lies equally about the nominal size.")
    return letter, grade


def _at(row: tuple[float | None, ...], i: int) -> float | None:
    return row[i] if i < len(row) else None


def _above(letter: str, n: int, i: int, k: int) -> float | None:
    """The lower deviation of a shaft j to zc, in micrometres."""
    if letter == "j":
        d = _at(_J_BELOW[n], i)
        return None if d is None else -d
    if letter == "k":
        return _K[k] if 4 <= n <= 7 and k < len(_K) else 0.0
    return _at(_ABOVE[letter], k)


def _below(letter: str, n: int, i: int, k: int) -> float | None:
    """The upper deviation of a hole J to ZC, in micrometres: that of the shaft with the other sign, raised from 3 to
    500 mm for the finer grades by the step from the next finer standard tolerance, so that P7/h6 fits like H7/p6."""
    if letter == "j":
        return _at(_J_ABOVE[n], i)
    large = i >= len(_IT["01"])
    if letter == "k":
        if n > 8 and i > 0:
            return None
        d: float | None = 0.0 if large else _K[k]
    elif letter == "n" and n > 8 and i > 0 and not large:
        return 0.0
    else:
        d = _at(_ABOVE[letter], k)
    if d is None or i == 0 or large or n > (8 if letter in ("k", "m", "n") else 7):
        return None if d is None else -d
    if n < 3:  # the steps are tabulated from IT3 on
        return None
    if letter == "m" and n == 6 and _SIZES[i] == 315:  # an exception in the table; the rule gives -11
        return -9.0
    return _IT[str(n)][i] - _IT[str(n - 1)][i] - d


def limits(text: str, size: float, hole: bool) -> tuple[float, float] | None:
    """The lower and upper limit deviation in mm of a class at a nominal size in mm, 0 and 0.021 for H7 at 20, or None
    where the standard has none (T6 at 10 mm, anything above 3150 mm)."""
    letter, grade = parse(text, hole)
    size = round(size, 6)  # 50 mm comes back from the model as 50.0000000001, which is not above 50
    if not 0 < size <= _SIZES[-1]:
        return None
    i, k = bisect_left(_SIZES, size), bisect_left(_FINE, size)
    low, n = letter.lower(), -1 if grade == "01" else int(grade)
    it = _at(_IT[grade], i)
    if low == "js":
        near: float | None = 0.0
    elif low in _BELOW:
        near = _at(_BELOW[low], k)
    else:
        near = _below(low, n, i, k) if hole else _above(low, n, i, k)
    small = size <= 1 and (n >= 14 or low in ("a", "b") or hole and low == "n" and n > 8)  # not for sizes up to 1 mm
    if it is None or near is None or small:
        return None
    if low == "js":
        pair = -it / 2, it / 2
    elif low in _BELOW:
        pair = (near, near + it) if hole else (-near - it, -near)
    else:
        pair = (near - it, near) if hole else (near, near + it)
    return round(pair[0] / 1000, 6) + 0.0, round(pair[1] / 1000, 6) + 0.0


def describe(hole: str, shaft: str, size: float) -> dict[str, Any]:
    """What a fit means at a size, for the answer of a tool: the limit deviations of the classes given ('' for none) and
    the clearance between them (negative: interference), or a warning where ISO 286 has no such class."""
    out: dict[str, Any] = {}
    found: dict[str, list[float]] = {}
    unknown = []
    for what, text in (("hole", hole), ("shaft", shaft)):
        if not text:
            continue
        try:
            pair = limits(text, size, what == "hole")
        except SwError as e:  # put there by someone else
            unknown.append(str(e))
            continue
        if pair is None:
            unknown.append(f"ISO 286 has no limits for {text} at {size:g} mm: use another class.")
        else:
            found[what] = list(pair)
    if len(found) == 2:
        (low, high), (thin, thick) = found["hole"], found["shaft"]
        found["clearance"] = [round(low - thick, 6) + 0.0, round(high - thin, 6) + 0.0]
    if found:
        out["fit_limits_mm"] = found
    if unknown:
        out["warning"] = " ".join(unknown)
    return out
