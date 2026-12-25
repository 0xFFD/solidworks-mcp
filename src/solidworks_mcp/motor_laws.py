"""Motors of a motion study that do not run at a constant speed: the law of their travel, checked before there is a study,
and how SolidWorks is told of it."""

from __future__ import annotations

import bisect
import contextlib
import math
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .com import SW, mm, rad
from .errors import SwError
from .shapes import formula
from .vtable import Interface

LAWS = ("oscillate", "move", "table", "formula")
# Frames a second of a study. SolidWorks leads its motors from frame to frame: a solved pose is the mean of the law at this one and the last, and
# where the law comes to rest a part on a linear motor stays where the last frame that moved it left it. More frames take no longer to solve. The
# solver steps by 1/1280 s, and of frames that are no whole number of its steps (25 or 50 a second) SolidWorks cuts off the rest, so they come early
_RATES, _FRAMES = (160, 80, 40, 20), 800
_OWN_RATE = 16  # what SolidWorks gives a new study
_GRID = 1 / 128  # s between two points of a table given to SolidWorks
_LONGEST = 150  # s of a study with a table
TOP_SPEED = 720.0  # deg/s: Basic Motion turns no motor faster than 120 rpm, at any frame rate


@dataclass
class Law:
    value: Callable[[float], float]  # the travel from the start (deg or mm) at a time (s)
    unit: str
    asked: tuple  # ("oscillate", travel, Hz), ("move", by, start, duration) or ("table",)
    points: list[tuple[float, float]] = field(default_factory=list)  # for a table
    travel: float = 0.0  # from the lowest to the highest value in the study
    fastest: float = 0.0  # per second
    step: float = 1 / _OWN_RATE  # s from one frame of the study to the next

    def around(self, t: float) -> tuple[float, float]:
        """The lowest and the highest pose that follows the law at a time: late by up to two steps, and 1 % of the travel off."""
        near = [self.value(t)]
        while self.unit == "mm" and t > 0 and abs(self.value(t) - near[0]) <= 1e-6 * self.travel:  # back to where it last moved
            t -= self.step / 16
        near += [self.value(max(0.0, t - 2 * self.step * k / 16)) for k in range(17)]
        slack = max(0.05, 0.01 * self.travel)
        return min(near) - slack, max(near) + slack


def rate_for(length: float) -> int:
    """The frames a second for a study of a given length (s)."""
    return next((r for r in _RATES if r * length <= _FRAMES), _OWN_RATE)


def set_rate(study: Any, length: float) -> int:
    """Give a study its frames a second, and say how many it has."""
    try:  # asked the usual way, its properties answer with the accuracy of the solver
        props = Interface(study.GetProperties(SW.C.swMotionStudyTypePhysicalSimulation), "IMotionStudyProperties")
        props.ask("SetFrameRate", rate_for(length))
        return props.ask("GetFrameRate") or _OWN_RATE
    except Exception:  # a version of SolidWorks that has them elsewhere
        return _OWN_RATE


def _number(where: str, name: str, value: Any) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        out = math.nan
    if isinstance(value, bool) or not math.isfinite(out):
        raise SwError(f"{where}: {name} needs a number, not {value!r}.")
    return out


def _fields(where: str, name: str, given: Any, needs: str, *allowed: str) -> dict[str, float]:
    if not isinstance(given, dict) or set(given) - set(allowed):
        raise SwError(f"{where}: {name} takes {needs}.")
    return {k: _number(where, f"{name}.{k}", v) for k, v in given.items() if v is not None}


def through(points: list[tuple[float, float]]) -> Callable[[float], float]:
    """A smooth curve through points that does not run past them (monotone cubics): level between two that are level.
    Before the first point and after the last it stays where it is."""
    x, y = [p[0] for p in points], [p[1] for p in points]
    h = [b - a for a, b in zip(x, x[1:])]
    s = [(b - a) / w for a, b, w in zip(y, y[1:], h)]

    def end(h0: float, h1: float, s0: float, s1: float) -> float:
        d = ((2 * h0 + h1) * s0 - h0 * s1) / (h0 + h1)
        if d * s0 <= 0:
            return 0.0
        return 3 * s0 if s0 * s1 <= 0 and abs(d) > 3 * abs(s0) else d

    if len(h) == 1:
        d = [s[0], s[0]]
    else:
        d = [end(h[0], h[1], s[0], s[1])]
        for k in range(1, len(h)):
            a, b = 2 * h[k] + h[k - 1], h[k] + 2 * h[k - 1]
            d.append((a + b) / (a / s[k - 1] + b / s[k]) if s[k - 1] * s[k] > 0 else 0.0)
        d.append(end(h[-1], h[-2], s[-1], s[-2]))

    def at(t: float) -> float:
        if t <= x[0] or t >= x[-1]:
            return y[0] if t <= x[0] else y[-1]
        k = bisect.bisect_right(x, t) - 1
        u = (t - x[k]) / h[k]
        return (y[k] * (1 + 2 * u) * (1 - u) ** 2 + h[k] * d[k] * u * (1 - u) ** 2 + y[k + 1] * u * u * (3 - 2 * u) - h[k] * d[k + 1] * u * u * (1 - u))

    return at


def _oscillate(where: str, given: Any, length: float) -> tuple[Callable[[float], float], tuple]:
    needs = "{amplitude, frequency} (to either side of the start) or {travel, frequency} (from the start and back), frequency in Hz"
    v = _fields(where, "oscillate", given, needs, "amplitude", "travel", "frequency")
    if "frequency" not in v or ("amplitude" in v) == ("travel" in v):
        raise SwError(f"{where}: oscillate takes {needs}.")
    f, rate = v["frequency"], rate_for(length)
    most = max(4, rate // 20)  # 20 steps show a swing to 1 % of its size
    if not 0 < f <= most:
        raise SwError(f"{where}: a frequency of {f:g} Hz cannot be shown. Basic Motion moves in steps of 1/{rate} s in a study of {length:g} s, so it takes more than 0 "
                      f"and at most {most} Hz: show the same swing slower" + (", or in a study of 5 s or less, which takes 8 Hz." if most < 8 else "."))
    if "travel" in v:
        size = v["travel"]
        return lambda t: size / 2 * (1 - math.cos(2 * math.pi * f * t)), ("oscillate", size, f)
    size = v["amplitude"]
    return lambda t: size * math.sin(2 * math.pi * f * t), ("table",)  # SolidWorks only swings to one side of the start


def _move(where: str, given: Any, length: float) -> tuple[Callable[[float], float], tuple]:
    needs = "{by, duration, start}: how far (deg or mm), in how many seconds, and from what time (default 0)"
    v = _fields(where, "move", given, needs, "by", "start", "duration")
    if not {"by", "duration"} <= v.keys():
        raise SwError(f"{where}: move takes {needs}.")
    by, start, lasts = v["by"], v.get("start", 0.0), v["duration"]
    if start < 0 or lasts <= 0:
        raise SwError(f"{where}: move starts at 0 s or later and lasts more than 0 s.")
    if start + lasts > length + 1e-9:
        raise SwError(f"{where}: the move ends at {start + lasts:g} s and the study at {length:g} s; set duration={start + lasts:g} or more.")

    def value(t: float) -> float:
        u = min(1.0, max(0.0, (t - start) / lasts))
        return by * u * u * (3 - 2 * u)

    return value, ("move", by, start, lasts)


def _table(where: str, given: Any, hold: bool, length: float) -> tuple[Callable[[float], float], list[float]]:
    rows = given if isinstance(given, (list, tuple)) else []
    if len(rows) < 2 or any(not isinstance(r, (list, tuple)) or len(r) != 2 for r in rows):
        raise SwError(f"{where}: table takes rows of [time in s, travel in deg or mm], two or more: [[0, 0], [0.5, 40], [1, 0]].")
    rows = [(_number(where, f"the time in table[{k}]", t), _number(where, f"the travel in table[{k}]", v)) for k, (t, v) in enumerate(rows)]
    if rows[0] != (0, 0):
        raise SwError(f"{where}: the table starts with [0, 0], where the parts are now, not with [{rows[0][0]:g}, {rows[0][1]:g}]: they would jump. "
                      "Its values are the travel from there.")
    for k, (a, b) in enumerate(zip(rows, rows[1:]), 1):
        if b[0] - a[0] < 0.001:
            raise SwError(f"{where}: table[{k}] is at {b[0]:g} s, not after {a[0]:g} s; the times go up, by 0.001 s or more.")
    end = rows[-1][0]
    if end > length + 1e-9:
        raise SwError(f"{where}: the table runs to {end:g} s and the study only to {length:g} s; set duration={end:g}.")
    if end < length - 1e-9 and not hold:
        raise SwError(f"{where}: the table ends at {end:g} s and the study at {length:g} s. Set hold=true to keep its last value until then, or duration={end:g}.")
    return through(rows), [t for t, _ in rows]


def _formula(where: str, given: Any, length: float) -> Callable[[float], float]:
    if not isinstance(given, str) or not given.strip():
        raise SwError(f"{where}: formula takes the travel (deg or mm) as an expression of the time t in seconds, such as '25*sin(2*pi*t)'.")
    try:
        f = formula(given.strip(), ["t"])
    except SwError as err:
        raise SwError(f"{where}: {err} The formula is one of t, the time in seconds.") from None

    def value(t: float) -> float:
        try:
            return f({"t": min(t, length)})
        except (ValueError, ArithmeticError) as err:
            raise SwError(f"{where}: the formula has no value at t = {t:g} s ({err}).") from None

    if abs(first := value(0.0)) > 1e-6:
        raise SwError(f"{where}: the formula is {first:g} at t = 0, where the parts are now: they would jump. Take it off: '{given.strip()} - ({first:.9g})'.")
    return value


def law_of(where: str, motor: dict[str, Any], length: float) -> Law | None:
    """The law of a motor in a study of a given length (s), checked; None for one of constant speed."""
    given = [k for k in ("rpm", "speed", *LAWS) if motor.get(k) is not None]
    kind = next((k for k in given if k in LAWS), None)
    if motor.get("hold") is not None and kind != "table":
        raise SwError(f"{where}: hold goes with table, to keep its last value until the study ends.")
    if kind is None:
        return None
    if len(given) > 1:
        raise SwError(f"{where} takes one of rpm, speed, {', '.join(LAWS)}, not {' and '.join(given)}.")
    turns = str(motor.get("kind", "rotary")).lower() == "rotary"
    marks: list[float] = []
    asked: tuple = ("table",)
    if kind == "oscillate":
        value, asked = _oscillate(where, motor["oscillate"], length)
    elif kind == "move":
        value, asked = _move(where, motor["move"], length)
    elif kind == "table":
        value, marks = _table(where, motor["table"], bool(motor.get("hold")), length)
    else:
        value = _formula(where, motor["formula"], length)
    if asked == ("table",) and length > _LONGEST:
        raise SwError(f"{where}: a study with a table, a formula or a swing to both sides takes at most {_LONGEST} s, not {length:g} s.")
    law = Law(value, "deg" if turns else "mm", asked, step=1 / rate_for(length))
    n = min(20000, max(200, math.ceil(length * 130)))
    seen = [value(length * k / n) for k in range(n + 1)]
    law.travel = max(seen) - min(seen)
    law.fastest = max(abs(b - a) for a, b in zip(seen, seen[1:])) * n / length
    if law.travel < 1e-6:
        raise SwError(f"{where}: its {kind} asks for no motion in the {length:g} s of the study.")
    step = min(n, max(1, round(n * law.step / length)))
    if max(abs(b - a) for w in {step, *(max(1, step // k) for k in (2, 4, 8))} for a, b in zip(seen, seen[w:])) > 0.8 * law.travel and length > law.step:
        raise SwError(f"{where}: its {kind} is too quick to be shown. Basic Motion moves in steps of 1/{1 / law.step:.0f} s, and most of the travel ({law.travel:g} {law.unit}) "
                      "falls between two of them: show the same motion slower, over a longer duration.")
    if asked == ("table",):
        law.points = _points(value, marks, length)
    return law


def _points(value: Callable[[float], float], marks: list[float], length: float) -> list[tuple[float, float]]:
    """The law as a table: every 1/128 s and at the times of a given table, to a little after the study, which may end on
    the step after."""
    times = sorted({0.0, length, *marks})
    last = math.ceil(length / _GRID) + 3
    for k in range(1, last + 1):
        t = k * _GRID
        i = bisect.bisect(times, t)
        if t - times[i - 1] > _GRID / 8 and (i == len(times) or times[i] - t > _GRID / 8):
            times.insert(i, t)
    return [(t, value(t)) for t in times]


def put(where: str, md: Any, law: Law, back: bool) -> None:
    """Give a motor its law. `back` turns its direction round, as a negative travel does: SolidWorks is given its size."""
    metric = rad if law.unit == "deg" else mm
    if law.asked[0] == "table":
        md.ReverseDirection = back
        md.InterpolatedMotor(SW.C.swSimulationMotorDrive_Displacement, 1)  # by cubics
        file, path = tempfile.mkstemp(suffix=".csv", prefix="motor_")
        try:
            with os.fdopen(file, "w", encoding="ascii", newline="\r\n") as f:
                f.writelines(f"{t:.6f},{metric(v):.10f}\n" for t, v in law.points)
            loaded = md.LoadSplineData(path)
        finally:
            with contextlib.suppress(PermissionError):  # still being read: left to the temporary folder
                os.unlink(path)
        if not loaded:
            raise SwError(f"{where}: SolidWorks did not take the table of its travel.")
        every = max(1, len(law.points) // 100)
        for (t0, _), (t1, _) in list(zip(law.points, law.points[1:]))[::every]:  # between the points, where it is SolidWorks that works it out
            t = (t0 + t1) / 2
            if abs(md.GetInterpolatedValue(t) - metric(law.value(t))) > metric(max(0.01 * law.travel, 1e-4)):
                raise SwError(f"{where}: SolidWorks reads the travel at {t:.3f} s another way than it was given. A smoother law, or the same over a longer "
                              "duration, may be taken.")
        return
    kind, size, *when = law.asked
    md.ReverseDirection = back != (size < 0)
    if kind == "oscillate":
        md.OscillatingMotor(metric(abs(size)), when[0])  # from one end to the other; in radians, though the help says degrees
    else:
        md.DistanceMotor(metric(abs(size)), *when)
