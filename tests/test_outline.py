"""Outlines from DXF files, without SolidWorks: what the reader makes of the file, and what it refuses."""

import math
import random
from collections import Counter

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest
from test_sketch import HALF, FakeArc, FakePoint, FakeSegment, fake  # noqa: F401 - fake is a fixture

from solidworks_mcp import dxf, shapes
from solidworks_mcp.errors import SwError


def groups(*pairs) -> str:
    return "".join(f"{code}\n{value}\n" for code, value in pairs)


def entity(kind, layer="0", *more, **at) -> str:
    """entity("LINE", "CUT", (60, 1), g10=0, g20=0, g11=5, g21=0): the groups g.. in the order given."""
    return groups((0, kind), (8, layer), *((int(k[1:]), v) for k, v in at.items()), *more)


def line(x1, y1, x2, y2, layer="0", *more):
    return entity("LINE", layer, *more, g10=x1, g20=y1, g11=x2, g21=y2)


def poly(points, closed=True, layer="0", *more):
    return entity("LWPOLYLINE", layer, (90, len(points)), (70, int(closed)), *(g for x, y, b in points for g in ((10, x), (20, y), (42, b))), *more)


def insert(name, layer="0", *more, x=0, y=0):
    return entity("INSERT", layer, (2, name), (10, x), (20, y), *more)


def block(name, *entities, x=0, y=0, flags=0):
    return groups((0, "BLOCK"), (8, "0"), (2, name), (70, flags), (10, x), (20, y), (30, 0)) + "".join(entities) + groups((0, "ENDBLK"))


def layer(name, flags=0, colour=7, line_type="CONTINUOUS"):
    return groups((0, "LAYER"), (2, name), (70, flags), (62, colour), (6, line_type))


def ltype(name, *dashes):
    """A line type: its dashes (above 0), gaps (below 0) and dots (0)."""
    return groups((0, "LTYPE"), (2, name), (70, 0), (3, ""), (72, 65), (73, len(dashes)), (40, sum(map(abs, dashes))), *((49, d) for d in dashes))


def document(*entities, units=4, layers=(), blocks=(), header=()) -> bytes:
    sections = [("HEADER", groups((9, "$ACADVER"), (1, "AC1027"), *(((9, "$INSUNITS"), (70, units)) if units is not None else ()), *header)),
                ("TABLES", groups((0, "TABLE"), (2, "LAYER")) + "".join(layers) + groups((0, "ENDTAB"))), ("BLOCKS", "".join(blocks)), ("ENTITIES", "".join(entities))]
    return ("".join(groups((0, "SECTION"), (2, name)) + body + groups((0, "ENDSEC")) for name, body in sections) + "0\nEOF\n").encode()


def read(data: bytes, **kw) -> dxf.Outline:
    return dxf.outline(dxf.load(data), **kw)


def area(curves) -> float:
    """What closed curves enclose, from many points on each."""
    if len(curves) == 1 and not shapes.curve_ends(curves[0]):
        way = [(0, False)]
    else:
        way = shapes.order_chain([tuple(shapes.curve_ends(c)) for c in curves], 1e-5)
    pts = [shapes.curve_point(curves[i], 1 - k / 2000 if back else k / 2000) for i, back in way for k in range(2000)]
    return abs(sum(p[0] * q[1] - q[0] * p[1] for p, q in zip(pts, pts[1:] + pts[:1]))) / 2


SLOT = [(0, -5, 0), (40, -5, 1), (40, 5, 0), (0, 5, 1)]


# ------------------------------------------------------------------------------------------ shapes


def test_bulges_are_arcs():
    out = read(document(poly(SLOT)))
    assert [c[0] for c in out.curves] == ["line", "arc", "line", "arc"]
    _, centre, r, start, end, ccw = out.curves[1]
    assert (centre, r, start, end, ccw) == (pytest.approx((40, 0)), pytest.approx(5), pytest.approx((40, -5)), pytest.approx((40, 5)), True)
    assert out.box == pytest.approx((-5, -5, 45, 5))
    assert area(out.curves) == pytest.approx(400 + 25 * math.pi, rel=1e-6)
    assert out.report["size"] == [50, 10] and out.report["units"] == "mm" and out.report["entities"] == 1
    assert dxf.joints(out.curves) == {"closed_outlines": 1}
    # an eighth of a turn each way: tan(22.5 deg) is a quarter circle over the chord
    for sign, centre in ((1, (5, 5)), (-1, (5, -5))):
        arc = read(document(poly([(0, 0, sign * math.tan(math.pi / 8)), (10, 0, 0)], closed=False))).curves[0]
        assert arc[1] == pytest.approx(centre) and arc[2] == pytest.approx(5 * math.sqrt(2)) and arc[5] is (sign > 0)
        assert shapes.turn(arc)[1] == pytest.approx(math.pi / 2)
    # more than half a circle, in the old form of a polyline
    old = entity("POLYLINE", "0", (66, 1), (70, 1)) + "".join(entity("VERTEX", "0", (42, b), g10=x, g20=0) for x, b in ((0, 2.0), (10, 0))) + groups((0, "SEQEND"))
    arc, side = read(document(old)).curves
    assert arc[2] == pytest.approx(10 * 5 / 8) and shapes.turn(arc)[1] == pytest.approx(4 * math.atan(2)) and side[0] == "line"


def test_arcs_seen_from_below_are_mirrored():
    below = ((210, 0), (220, 0), (230, -1))
    arc = entity("ARC", "0", *below, g10=10, g20=0, g40=5, g50=0, g51=90)
    out = read(document(arc, entity("CIRCLE", "0", *below, g10=3, g20=4, g40=1), line(1, 2, 3, 4, "0", *below)))
    _, centre, r, start, end, ccw = out.curves[0]  # counterclockwise from (15, 0) to (10, 5) with x turned round
    assert (centre, start, end, ccw) == (pytest.approx((-10, 0)), pytest.approx((-15, 0)), pytest.approx((-10, 5)), False)
    assert out.curves[1][1] == pytest.approx((-3, 4))
    assert out.curves[2] == ("line", (1, 2), (3, 4))  # the ends of a line are not in the plane of its direction
    tilted = entity("CIRCLE", "0", (210, 1), (220, 0), (230, 0), g10=3, g20=4, g40=1)
    assert read(document(line(0, 0, 1, 0), tilted)).report["ignored"] == {"CIRCLE (in a tilted plane)": 1}


def test_blocks_are_placed_turned_scaled_and_nested():
    # a 10 x 4 plate with its corner at the base point, twice as large and upright
    plate = block("Plate", poly([(1, 1, 0), (11, 1, 0), (11, 5, 0), (1, 5, 0)]), entity("CIRCLE", "HOLES", g10=3, g20=3, g40=1), x=1, y=1)
    out = read(document(insert("PLATE", "CUT", (41, 2), (42, 2), (50, 90), x=100, y=0), blocks=[plate]))
    assert out.box == pytest.approx((92, 0, 100, 20))
    assert out.report["by_layer"] == {"CUT": 1, "HOLES": 1}  # layer 0 inside a block is the layer the block stands on
    assert out.curves[-1][1:3] == (pytest.approx((96, 4)), pytest.approx(2))
    # rows and columns of a block that holds another one; the distances are not scaled
    grid = block("Grid", insert("Plate", x=1, y=0))
    out = read(document(insert("Grid", "0", (41, 0.5), (42, 0.5), (70, 3), (71, 2), (44, 20), (45, 30)), blocks=[plate, grid]))
    assert out.box == pytest.approx((0.5, 0, 0.5 + 40 + 5, 30 + 2)) and len(out.curves) == 6 * 5
    # a turned block in a stretched one is slanted, which no single placement can say
    slant = block("Slant", insert("Corner", "0", (41, 2), (50, 30), x=3, y=4))
    corner = block("Corner", line(0, 0, 10, 0), line(0, 0, 0, 5))
    out = read(document(insert("Slant", "0", (42, 1.5), x=100), blocks=[corner, slant]))
    r3 = 5 * math.sqrt(3)
    assert out.curves == [("line", (103, 6), pytest.approx((103 + 2 * r3, 21))), ("line", (103, 6), pytest.approx((100.5, 1.5 * (4 + r3 / 2))))]
    # stretched, a circle is an ellipse and an arc part of one
    round_ = block("Round", entity("CIRCLE", g10=0, g20=0, g40=5), entity("ARC", g10=0, g20=0, g40=8, g50=0, g51=90))
    circle, arc = read(document(insert("Round", "0", (41, 3), (42, 1), (50, 90)), blocks=[round_])).curves
    assert circle[0] == "ellipse" and area([circle]) == pytest.approx(math.pi * 15 * 5, rel=1e-5)
    assert math.hypot(*circle[2]) == pytest.approx(15) and circle[2][0] == pytest.approx(0, abs=1e-9)
    assert arc[4:] == (pytest.approx((0, 24)), pytest.approx((-8, 0)), True)
    # mirrored by a negative scale, an arc turns the other way
    arc = read(document(insert("Round", "0", (41, -1)), blocks=[round_])).curves[1]
    assert arc[0] == "arc" and arc[3:] == (pytest.approx((-8, 0)), pytest.approx((0, 8)), False)


def test_blocks_that_cannot_be_drawn_are_named():
    deep = [block(f"B{k}", insert(f"B{k + 1}")) for k in range(12)] + [block("B12", line(0, 0, 1, 0))]
    out = read(document(line(0, 0, 9, 0), insert("Gone"), insert("Xref"), insert("Loop"), insert("B0"), insert("B12", "0", (41, 0)), insert("B12", "0", (210, 1), (230, 0)),
                        blocks=[*deep, block("Loop", line(0, 1, 9, 1), insert("Loop")), block("Xref", flags=4)]))
    assert out.report["blocks_not_expanded"] == {"Gone": "not in the file", "Xref": "a drawing of its own that this file only refers to", "Loop": "contains itself",
                                                 "B8": "more than 8 blocks deep", "B12": "placed with a scale of 0"}
    assert out.report["entities"] == 2
    bomb = [block(f"B{k}", *[insert(f"B{k + 1}")] * 30) for k in range(6)] + [block("B6", line(0, 0, 1, 0))]
    with pytest.raises(SwError, match="draws more than 100000 entities"):
        read(document(insert("B0"), blocks=bomb))


def test_ellipses():
    whole = entity("ELLIPSE", g10=10, g20=0, g11=0, g21=20, g40=0.5)
    half = entity("ELLIPSE", "0", (210, 0), (220, 0), (230, -1), g10=0, g20=0, g11=20, g21=0, g40=0.5, g41=0, g42=math.pi)
    full, part = read(document(whole, half)).curves
    assert full[4] is None and shapes.curves_box([full]) == pytest.approx((0, -20, 20, 20))
    assert part[4:] == (pytest.approx((20, 0)), pytest.approx((-20, 0)), False)  # seen from below it runs the other way
    assert shapes.curves_box([part]) == pytest.approx((-20, -10, 20, 0))
    assert area([part, ("line", (-20, 0), (20, 0))]) == pytest.approx(math.pi * 100, rel=1e-5)
    assert read(document(entity("ELLIPSE", g10=1, g20=2, g11=3, g21=0, g40=1))).curves == [("arc", (1, 2), 3, None, None, True)]


# ------------------------------------------------------------------------------------------ splines


def spline(degree, knots, points, weights=(), fit=(), flags=8):
    return entity("SPLINE", "0", (70, flags), (71, degree), *((40, k) for k in knots), *((41, w) for w in weights),
                  *(g for x, y in points for g in ((10, x), (20, y), (30, 0))), *(g for x, y in fit for g in ((11, x), (21, y), (31, 0))))


def basis(i, p, knots, u):
    """Cox-de Boor: the definition of a B-spline, for comparison."""
    if p == 0:
        return float(knots[i] <= u < knots[i + 1])
    a, b = knots[i + p] - knots[i], knots[i + p + 1] - knots[i + 1]
    return ((u - knots[i]) / a * basis(i, p - 1, knots, u) if a else 0) + ((knots[i + p + 1] - u) / b * basis(i + 1, p - 1, knots, u) if b else 0)


def by_definition(p, knots, pts, u, w=None):
    n = [basis(i, p, knots, u) * (w[i] if w else 1) for i in range(len(pts))]
    return tuple(sum(k * q[c] for k, q in zip(n, pts)) / sum(n) for c in (0, 1))


def gap(p, curves):
    return min(min(math.dist(p, shapes.curve_point(c, k / 2000)) for k in range(2001)) for c in curves)


def test_splines_keep_their_shape():
    pts = [(0, 0), (10, 30), (30, 35), (50, -10), (70, 20), (90, 0)]
    clamped = [0, 0, 0, 0, 0.3, 0.55, 1, 1, 1, 1]
    out = read(document(spline(3, clamped, pts)))
    assert out.curves == [("spline", 3, tuple(clamped), tuple(pts), None)]
    for k in range(20):
        assert shapes.curve_point(out.curves[0], k / 20) == pytest.approx(by_definition(3, clamped, pts, k / 20))
    top = max(by_definition(3, clamped, pts, k / 5000)[1] for k in range(5000))
    assert out.box == pytest.approx((0, min(0, out.box[1]), 90, top), abs=1e-5)
    # a closed one with evenly spaced knots, as periodic splines are written: two halves that end where the definition says
    ring = [(20 * math.cos(math.pi * k / 4), 15 * math.sin(math.pi * k / 4)) for k in range(8)]
    knots, ctrl = list(range(-3, 12)), [*ring, *ring[:3]]
    out = read(document(spline(3, knots, ctrl, flags=11)))
    assert len(out.curves) == 2 and dxf.joints(out.curves) == {"closed_outlines": 1}
    assert max(gap(by_definition(3, knots, ctrl, u / 4), out.curves) for u in range(32)) < 0.01
    # weights: a quarter circle about the origin, moved away from it
    w = [1, math.sqrt(0.5), 1]
    s = ("spline", 2, (0, 0, 0, 1, 1, 1), ((60, 0), (60, 40), (30, 40)), (1, 3, 1))
    assert shapes.curve_point(s, 0.3) == pytest.approx(by_definition(2, s[2], s[3], 0.3, s[4]))
    assert all(shapes.curve_point(shapes.split_spline(s, 0.4)[1], k) == pytest.approx(shapes.curve_point(s, 0.4 + 0.6 * k)) for k in (0, 0.5, 1))
    quarter = read(document(spline(2, [0, 0, 0, 1, 1, 1], [(30, 0), (30, 20), (10, 20)], w))).curves[0]
    assert quarter[0] == "arc" and (*quarter[1], quarter[2]) == pytest.approx((10, 0, 20)) and quarter[5] is True


def test_splines_with_corners_are_cut_there():
    # two Bezier curves in one spline (a knot three times over) that meet at an angle, and a zigzag of degree 1
    pts = [(0, 0), (0, 10), (10, 20), (20, 20), (20, 10), (30, 0), (40, 0)]
    out = read(document(spline(3, [0, 0, 0, 0, 1, 1, 1, 2, 2, 2, 2], pts), spline(1, [0, 0, 1, 2, 2], [(0, 0), (20, -20), (40, 0)])))
    assert [(c[0], c[1]) for c in out.curves[:2]] == [("spline", 3)] * 2 and out.curves[0][3] == tuple(pts[:4]) and out.curves[1][3] == tuple(pts[3:])
    assert out.curves[2:] == [("line", (0, 0), (20, -20)), ("line", (20, -20), (40, 0))]
    assert dxf.joints(out.curves) == {"closed_outlines": 1}
    straight = read(document(spline(3, [0, 0, 0, 0, 1, 1, 1, 1], [(0, 0), (1, 2), (3, 6), (5, 10)]))).curves
    assert straight == [("line", (0, 0), (5, 10))]
    loose = read(document(spline(3, [], [], fit=[(0, 0), (5, 5), (10, 0)])))
    assert loose.curves == [("through", ((0, 0), (5, 5), (10, 0)))] and "its own curve" in loose.report["notes"][0]
    assert read(document(line(0, 0, 1, 0), spline(3, [0, 1], [(0, 0), (5, 5)]))).report["ignored"] == {"SPLINE (damaged)": 1}
    # a knot once more than its degree lets go of the curve: two pieces that need not meet
    apart = read(document(spline(2, [0, 0, 0, 1, 1, 1, 2, 2, 2], [(0, 0), (5, 9), (10, 0), (12, 0), (15, 9), (20, 0)]))).curves
    assert [c[2:4] for c in apart] == [((0, 0, 0, 1, 1, 1), ((0, 0), (5, 9), (10, 0))), ((1, 1, 1, 2, 2, 2), ((12, 0), (15, 9), (20, 0)))]


def test_a_long_chain_of_curves_in_one_spline():
    pts = [(k, math.sin(k) * (k % 3)) for k in range(3 * 1500 + 1)]
    out = read(document(spline(3, [0] * 4 + [k for k in range(1, 1500) for _ in range(3)] + [1500] * 4, pts)))
    assert [(c[2], c[3]) for c in out.curves] == [((k,) * 4 + (k + 1,) * 4, tuple(pts[3 * k:3 * k + 4])) for k in range(1500)]


# ------------------------------------------------------------------------------------------ units


@pytest.mark.parametrize("code,mm", [(1, 25.4), (2, 304.8), (4, 1), (5, 10), (6, 1000), (9, 0.0254), (10, 914.4), (13, 0.001), (14, 100), (21, 304.8006096)])
def test_units_of_the_file(code, mm):
    out = read(document(line(0, 0, 100, 0), units=code))
    assert out.box[2] == pytest.approx(100 * mm) and out.report["units"] == dxf.UNITS[code][0]


def test_a_file_without_units_is_a_question():
    square = line(0, 0, 4, 0), line(4, 0, 4, 2)
    for units, says in ((None, r"\$INSUNITS is missing"), (0, r"\$INSUNITS is 0"), (18, r"\$INSUNITS is 18, which is no usable unit")):
        with pytest.raises(SwError, match=rf"{says}\).*in mm the outline measures 4 x 2 mm, in inches 101.6 x 50.8 mm.*units:'mm' or units:'inch'"):
            read(document(*square, units=units))
    with pytest.raises(SwError, match=r"\$MEASUREMENT says inches, which is only a hint"):
        read(document(*square, units=0, header=((9, "$MEASUREMENT"), (70, 0))))
    assert read(document(*square, units=None), units="inch").report["units"] == "inch (as asked)"
    out = read(document(*square, units=1), units="mm", scale=2)
    assert out.report["size"] == [8, 4] and out.report["units"] == "mm (as asked, but the file says inch)"
    assert read(document(*square), units="Feet").report["size"] == [1219.2, 609.6]
    for kw, message in (({"units": "cubit"}, "units 'cubit' is not known"), ({"scale": 0}, "scale is a number above 0"), ({"scale": -1}, "above 0")):
        with pytest.raises(SwError, match=message):
            read(document(*square), **kw)


# ------------------------------------------------------------------------------------------ layers and what is left out


def test_layers_and_everything_that_is_not_drawn():
    data = document(
        poly(SLOT, True, "CUT"), line(0, 0, 40, 0, "CUT", (6, "CENTER2")), entity("CIRCLE", "Cut", g10=20, g20=0, g40=2), entity("TEXT", "CUT", (1, "PN 1")),
        entity("TEXT", "NOTES", (1, "x")), entity("HATCH", "CUT"), line(0, 9, 9, 9, "HID"), line(0, 8, 9, 8, "ICE"), entity("POINT", "CUT", g10=0, g20=0),
        line(0, 0, 9, 9, "CUT", (67, 1)), line(0, 0, 9, 9, "CUT", (60, 1)), entity("LINE", "CUT", g10=0, g20=0, g30=0, g11=9, g21=0, g31=9),
        layers=[layer("CUT"), layer("HID", colour=-7), layer("ICE", flags=1), layer("BEND", line_type="PHANTOM")])
    out = read(data)
    assert out.report["by_layer"] == {"CUT": 3} and out.report["other_layers"] == {"HID (off)": 1, "ICE (frozen)": 1}
    assert out.report["ignored"] == {"TEXT": 2, "HATCH": 1, "POINT": 1, "LINE (on a paper sheet)": 1, "LINE (invisible)": 1, "LINE (not flat)": 1}
    assert out.report["line_types"] == {"CENTER2": 1} and "is construction geometry" in out.report["notes"][0]
    assert len(out.curves) == 5 and out.broken == [("line", (0, 0), (40, 0))] and dxf.joints(out.curves) == {"closed_outlines": 2}
    assert read(data, broken_lines="skip").broken == [] and len(read(data, broken_lines="Solid").curves) == 6
    with pytest.raises(SwError, match="'construction', 'skip' or 'solid'"):
        read(data, broken_lines="dashed")
    only = document(line(0, 0, 9, 0, "BEND"), layers=[layer("BEND", line_type="PHANTOM")])
    with pytest.raises(SwError, match="nothing to draw .* skipped for their line type: PHANTOM 1"):
        read(only, broken_lines="skip")
    bends = read(only)  # nothing but broken lines: they are what is wanted
    assert len(bends.curves) == 1 and not bends.broken and "are part of the outline" in bends.report["notes"][0]
    named = read(data, layers=["hid"])  # asked for by name, a layer that is switched off counts
    assert named.curves == [("line", (0, 9), (9, 9))] and named.report["other_layers"] == {"CUT": 9, "NOTES": 1, "ICE": 1}
    with pytest.raises(SwError, match=r"no layer 'CUTS'\. Its layers with something on them: CUT 3, NOTES 1"):
        read(data, layers=["CUTS", "CUT"])
    with pytest.raises(SwError, match=r"nothing to draw on BEND .* on other layers: CUT 9"):
        read(data, layers=["BEND"])
    with pytest.raises(SwError, match=r"nothing to draw on NOTES .* not drawn: TEXT 1"):
        read(data, layers=["NOTES"])
    with pytest.raises(SwError, match="The drawing is empty"):
        read(document())


def test_a_line_is_broken_when_its_type_has_gaps():
    plate = [(0, 0, 0), (50, 0, 0), (50, 30, 0), (0, 30, 0)]
    types = [ltype("ByBlock"), ltype("ByLayer"), ltype("Continuous"), ltype("SOLIDFONT"), ltype("Sect", 12, -3, 0, -3)]
    hole = entity("CIRCLE", "0", (6, "CONTINUOUS"), g10=20, g20=15, g40=2)
    out = read(document(poly(plate, True, "0", (6, "SolidFont")), hole, line(0, 5, 50, 5, "AXES"), line(0, 9, 50, 9, "0", (6, "SECT")), line(0, 12, 50, 12, "0", (6, "HIDDEN2")),
                        layers=[layer("AXES", line_type="Sect"), *types]))
    assert out.report["size"] == [50, 30] and len(out.curves) == 5 and len(out.broken) == 3
    assert out.report["line_types"] == {"SECT": 2, "HIDDEN2": 1}  # one that is not in the table goes by its name
    # what is BYBLOCK in a block is drawn as the block is placed, also through a block between them
    mark = block("Mark", line(-10, 0, 60, 0, "0", (6, "BYBLOCK")))
    outer = block("Outer", insert("Mark", "0", (6, "BYBLOCK")))
    for name, placed, broken in (("Mark", (6, "SECT"), 1), ("Outer", (6, "SECT"), 1), ("Outer", (6, "SOLIDFONT"), 0), ("Outer", (62, 7), 0)):
        out = read(document(poly(SLOT), insert(name, "0", placed), blocks=[mark, outer], layers=types))
        assert (len(out.curves), len(out.broken), out.report["size"]) == ((4, 1, [50, 10]) if broken else (5, 0, [70, 10]))
    # the layer of the block, which is that of a BYLAYER line in it as well
    out = read(document(poly(SLOT), insert("Mark", "AXES"), insert("Plain", "AXES"), blocks=[mark, block("Plain", line(0, 1, 9, 1))], layers=[layer("AXES", line_type="Sect"), *types]))
    assert out.report["line_types"] == {"SECT": 2} and out.report["size"] == [50, 10]


@pytest.mark.parametrize("units,side,z", [(4, 0.5, 1e-6), (4, 20, 0.005), (6, 0.05, 1e-7), (1, 1, 3e-4)])
def test_flat_is_what_lies_within_a_hundredth_of_a_millimetre(units, side, z):
    slanted = lambda dz: document(line(0, 0, side, 0), entity("LINE", g10=side, g20=0, g30=0, g11=0, g21=side, g31=dz), entity("LINE", g10=0, g20=side, g30=dz, g11=0, g21=0, g31=0), units=units)  # noqa: E731
    out = read(slanted(z))
    assert dxf.joints(out.curves) == {"closed_outlines": 1} and "notes" not in out.report and "ignored" not in out.report
    assert read(slanted(0.011 / dxf.UNITS[units][1])).report["ignored"] == {"LINE (not flat)": 2}
    assert read(slanted(z), scale=0.011 / z / dxf.UNITS[units][1]).report["ignored"] == {"LINE (not flat)": 2}


def test_flat_goes_for_all_kinds_and_for_scaled_blocks():
    bent = lambda z: [entity("ELLIPSE", g10=0, g20=0, g30=5, g11=8, g21=0, g31=z, g40=0.5), entity("SPLINE", "0", (71, 1), *((40, k) for k in (0, 0, 1, 1)), *((c, v) for p in ((0, 0, 5), (9, 9, 5 + z)) for c, v in zip((10, 20, 30), p))),  # noqa: E731
                      entity("POLYLINE", "0", (66, 1), (70, 8)) + "".join(entity("VERTEX", "0", g10=x, g20=1, g30=h) for x, h in ((0, 5), (9, 5 + z))) + groups((0, "SEQEND"))]
    assert len(read(document(*bent(0.009))).curves) == 3 and read(document(line(0, 0, 1, 0), *bent(0.011))).report["ignored"] == {"ELLIPSE (not flat)": 1, "SPLINE (not flat)": 1, "POLYLINE (not flat)": 1}
    inches = document(line(0, 0, 1, 0), insert("B", "0", (41, 25.4), (42, 25.4), (43, 25.4)), blocks=[block("B", *bent(0.009))])
    assert sum(read(inches).report["ignored"].values()) == 3


def test_widths_and_heights_are_said():
    out = read(document(poly(SLOT, True, "0", (43, 1.5)), poly(SLOT, True, "0", (38, 7))))
    assert out.report["dropped_duplicates"] == 4 and len(out.curves) == 4
    assert out.report["notes"] == ["the file's shapes lie at 2 heights (0, 7); all are drawn in one plane", "1 polylines are drawn with a width; their centre lines were taken"]


# ------------------------------------------------------------------------------------------ cleaning


def test_doubled_segments_go_and_rounded_corners_close():
    # a rectangle with rounded coordinates, one side twice (once reversed), a speck and a tail
    data = document(line(0, 0, 50, 0), line(50.004, 0.003, 50, 30), line(50, 30, 0, 30), line(0, 30, 50, 30), line(0, 30, 0, 0), line(20, 0, 20.001, 0), line(50, 30, 60, 30),
                    entity("CIRCLE", g10=9, g20=9, g40=2), entity("CIRCLE", g10=9, g20=9, g40=2))
    out = read(data)
    assert len(out.curves) == 6 and (out.report["dropped_duplicates"], out.report["dropped_zero_length"]) == (2, 1)
    assert out.report["closed_gaps"] == {"count": 1, "widest": 0.005}
    assert dxf.joints(out.curves) == {"closed_outlines": 1, "open_ends": [[60, 30]], "branches": [[50, 30]]}
    clean = read(document(line(0, 0, 50, 0), line(50.004, 0.003, 50, 30), line(50, 30, 0, 30), line(0, 30, 0, 0)))
    assert dxf.joints(clean.curves) == {"closed_outlines": 1}
    apart = read(document(line(0, 0, 50, 0), line(50.02, 0, 50, 30), line(50, 30, 0, 0)))  # more than rounding: said, not mended
    assert "closed_gaps" not in apart.report and dxf.joints(apart.curves) == {"closed_outlines": 0, "open_ends": [[50, 0], [50.02, 0]]}


def test_holes_and_radii_in_very_short_sides_stay():
    """A 0.5 mm hole in 360 sides of 0.009 mm: 180 of 0.017 mm are left of them, whose area is 90 r2 sin 2 deg."""
    plate = poly([(0, 0, 0), (50, 0, 0), (50, 30, 0), (0, 30, 0)])
    ring = [(20 + 0.5 * math.cos(math.radians(k)), 15 + 0.5 * math.sin(math.radians(k))) for k in range(360)]
    sides = [(*p, *q) for p, q in zip(ring, ring[1:] + ring[:1])]
    mixed = [s if k % 3 else (*s[2:], *s[:2]) for k, s in enumerate(sides)]
    random.Random(1).shuffle(mixed)
    chain = [p for (ax, ay, bx, by) in sides for p in ((ax, ay), ((2 * ax + bx) / 3, (2 * ay + by) / 3), ((ax + 2 * bx) / 3, (ay + 2 * by) / 3))] + ring[:1]
    beziers = spline(3, [0] * 4 + [k for k in range(1, 360) for _ in range(3)] + [360] * 4, chain)
    for hole, twice in (([poly([(*p, 0) for p in ring])], 0), ([line(*s) for s in sides], 0), ([line(*s) for s in mixed], 0), ([beziers], 0), ([line(*s) for s in sides + mixed], 360)):
        out = read(document(plate, *hole))
        assert out.report["merged_short_sides"] == 360 and out.report.get("dropped_duplicates", 0) == twice and "dropped_zero_length" not in out.report
        assert dxf.joints(out.curves) == {"closed_outlines": 2} and len(out.curves) == 4 + 180
        assert area(out.curves[4:]) == pytest.approx(90 * 0.25 * math.sin(math.radians(2)), rel=1e-3)
    # a radius of 1.1 mm in half degrees between two sides of a plate: the ends of the sides stay where they are
    bend = [(10 + 1.1 * math.sin(math.radians(k / 2)), 1.1 - 1.1 * math.cos(math.radians(k / 2)), 0) for k in range(181)]
    out = read(document(poly([(0, 0, 0), *bend, (11.1, 20, 0), (0, 20, 0)])))
    assert dxf.joints(out.curves) == {"closed_outlines": 1} and out.report["merged_short_sides"] == 180 and "closed_gaps" not in out.report
    assert area(out.curves) == pytest.approx(11.1 * 20 - (1 - math.pi / 4) * 1.21, abs=1e-4)
    # specks are still nothing, however many sides they have
    speck = [(9 + 0.004 * math.cos(k), 9 + 0.004 * math.sin(k), 0) for k in range(6)]
    assert read(document(plate, poly(speck), line(3, 3, 3.004, 3))).report["dropped_zero_length"] == 7


def test_curves_that_only_look_alike_both_stay():
    rings = [entity("ELLIPSE", g10=0, g20=0, g11=25, g21=0, g40=q) for q in (0.8, 0.4)]
    assert len(read(document(*rings)).curves) == 2
    # the same upright ellipse, by either end of an axis that is not quite upright
    upright = [entity("ELLIPSE", g10=0, g20=0, g11=x, g21=y, g40=0.5) for x, y in ((1e-12, 25), (-1e-12, 25), (0, -25))]
    assert read(document(*upright)).report["dropped_duplicates"] == 2
    # two S curves over the same line: ends and middle are the same
    knots = [0] * 4 + [1] * 4
    wave, other = ([(0, 0), (10, s * 15), (20, -s * 15), (30, 0)] for s in (1, -1))
    out = read(document(spline(3, knots, wave), spline(3, knots, other), spline(3, knots, wave[::-1])))
    assert dxf.joints(out.curves) == {"closed_outlines": 1} and out.report["dropped_duplicates"] == 1
    # and as mirror images: only what is its own image is drawn once
    oval = lambda x, q: entity("ELLIPSE", g10=x, g20=0, g11=0, g21=5, g40=q)  # noqa: E731
    for what, mirror, n in (([spline(3, knots, wave)], "up_down", 2), ([spline(3, knots, wave)], "both", 4), ([spline(3, knots, wave), spline(3, knots, other[::-1])], "up_down", 1),
                            ([oval(40, 0.8), oval(-40, 0.4)], "left_right", 2), ([oval(40, 0.8), oval(-40, 0.8)], "left_right", 1)):
        assert len(shapes.expand_mirror({"type": "dxf", "_curves": read(document(*what)).curves, "mirror": mirror})) == n


def test_arcs_keep_their_ends_and_lines_come_to_them():
    # a slot of lines and arcs with coordinates to two places: 10 deg off level, R 5
    c, s = math.cos(math.radians(10)), math.sin(math.radians(10))
    at = lambda x, y: (round(x * c - y * s, 2), round(x * s + y * c, 2))
    (ax, ay), (bx, by), (p, q), (r, t) = at(0, -5), at(40, -5), at(40, 5), at(0, 5)
    data = document(line(ax, ay, bx, by), line(p, q, r, t), entity("ARC", g10=round(40 * c, 2), g20=round(40 * s, 2), g40=5, g50=-80, g51=100), entity("ARC", g10=0, g20=0, g40=5, g50=100, g51=280))
    out = read(data)
    assert dxf.joints(out.curves) == {"closed_outlines": 1} and out.report["closed_gaps"]["count"] == 4
    assert area(out.curves) == pytest.approx(400 + 25 * math.pi, rel=5e-4)
    assert all(abs(math.dist(x[1], e) - x[2]) < 1e-9 for x in out.curves if x[0] == "arc" for e in x[3:5])
    # two arcs that miss each other: one of them gives way, and both stay arcs
    two = read(document(entity("ARC", g10=0, g20=0, g40=10, g50=0, g51=180), entity("ARC", g10=0.004, g20=0, g40=10, g50=180, g51=360)))
    assert dxf.joints(two.curves) == {"closed_outlines": 1} and [x[2] for x in two.curves] == pytest.approx([10, 10], abs=0.005)


def test_ellipses_that_meet():
    half = lambda t0, t1, ratio=0.5: entity("ELLIPSE", g10=0, g20=0, g11=100, g21=0, g40=ratio, g41=t0, g42=t1)  # noqa: E731
    for ends, gaps in (((3.141593, 6.283185), None), ((3.1416, 6.2832), {"count": 1, "widest": 0.00073})):  # six decimals and four
        out = read(document(half(0, ends[0]), half(*ends)))
        assert dxf.joints(out.curves) == {"closed_outlines": 1} and out.report.get("closed_gaps") == gaps
        assert area(out.curves) == pytest.approx(math.pi * 5000, rel=1e-5)
        for c in out.curves:
            assert (math.hypot(*c[2]), math.hypot(*c[3])) == pytest.approx((100, 50), abs=1e-6)
            assert [shapes.curve_point(c, k) for k in (0, 1)] == [pytest.approx(p, abs=1e-9) for p in shapes.curve_ends(c)]
    out = read(document(half(0, 3.1416), half(3.1416, 6.2832, 0.3)))
    assert dxf.joints(out.curves) == {"closed_outlines": 1} and out.report["closed_gaps"]["count"] == 2
    # an arc of 310 degrees and half an ellipse across its opening
    a, r = math.radians(25), 10
    arc = ("arc", (0, 0), r, (r * math.cos(a), r * math.sin(a)), (r * math.cos(a), -r * math.sin(a)), True)
    x, y = r * math.cos(a), r * math.sin(a) + 0.002
    curves, count, widest = dxf.joined([arc, ("ellipse", (x, 0), (0, y), (2, 0), (x, -y), (x, y), True)])
    assert dxf.joints(curves) == {"closed_outlines": 1} and (count, widest) == (2, pytest.approx(0.002))
    # the ends of an almost full circle: moving one by the gap would swing it far out, so it stays open and nothing else is said
    a = math.radians(0.2)
    arc = ("arc", (0, 0), r, (r * math.cos(a), r * math.sin(a)), (r * math.cos(a), -r * math.sin(a)), True)
    end = (r * math.cos(a) + 0.006, r * math.sin(a))
    centre = shapes.arc_centre((30, 0), end, arc[4])
    curves = [arc, ("arc", centre, math.dist(centre, end), end, arc[4], False)]
    assert dxf.joined(curves) == (curves, 0, 0.0)


def test_too_much_for_a_sketch():
    many = document(*(line(k, 0, k, 5, "A" if k % 3 else "B") for k in range(2400)))
    with pytest.raises(SwError, match=r"would draw 2400 segments; at most 2000 .*A 1600, B 800"):
        read(many)
    assert len(read(many, layers=["B"]).curves) == 800
    with pytest.raises(SwError, match="smaller than 0.01 mm"):
        read(document(line(0, 0, 5, 0), units=12))


def test_small_files_make_little_work(monkeypatch):
    calls = Counter()

    def counted(owner, name):
        real = getattr(owner, name)
        monkeypatch.setattr(owner, name, lambda *a, **k: calls.update([name]) or real(*a, **k))

    counted(dxf._Reader, "read")
    counted(dxf, "_drawn")
    grid = lambda name, n: insert(name, "0", (70, n), (71, n), (44, 1), (45, 1))  # noqa: E731
    one = line(0, 0, 1, 0)
    out = read(document(grid("A", 300), one, blocks=[block("E"), block("A", grid("E", 316))]))  # 9e9 places for nothing
    assert len(out.curves) == 1 and calls["read"] == 1 + 300 * 300
    mesh = entity("POLYLINE", "0", (66, 1), (70, 16)) + entity("VERTEX", g10=0, g20=0) + groups((0, "SEQEND"))
    assert read(document(grid("M", 20), one, blocks=[block("M", mesh)])).report["ignored"] == {"POLYLINE (mesh)": 400}
    sides = poly([(k % 50 + 0.1 * (k % 3), k // 50, 0) for k in range(1000)])
    with pytest.raises(SwError, match=r"would draw more than 50000 segments; at most 2000 .* so far: 0 51\)"):
        read(document(grid("P", 300), blocks=[block("P", sides)]))
    wave = spline(1, [0, *range(500), 499], [(k, k % 7) for k in range(500)])
    with pytest.raises(SwError, match=r"splines with more than 200000 points; .* so far: 0 401\)"):
        read(document(grid("S", 300), blocks=[block("S", wave)]))
    assert calls["_drawn"] == 1 + 2 + 1 + 1  # each entity once, however often it is placed


# ------------------------------------------------------------------------------------------ files


@pytest.mark.parametrize("data,message", [
    (b"AutoCAD Binary DXF\r\n\x1a\x00\x00", "binary DXF"),
    (b"AC1027\x00\x00\x00", "DWG file"),
    (b"<svg></svg>\n<g/>\n", "line 1 should hold a group code"),
    (b"0\nSECTION\n2\nHEADER\n0\nENDSEC\n0\nEOF\n", "no ENTITIES section"),
    (b"", "no ENTITIES section"),
    (document(entity("LINE", g10=0, g20=0, g11="1,5", g21=0)), "group 11 of a LINE should be a number but reads '1,5'"),
    (document(entity("LINE", g10=0, g20=0)), "a LINE lacks group 11"),
    (document(entity("CIRCLE", g10=0, g20=0, g40="nan")), "should be a number"),
])
def test_files_that_are_not_read(data, message):
    with pytest.raises(SwError, match=message):
        read(data)


def test_names_in_old_and_new_encodings():
    for data in (document(line(0, 0, 5, 0, "Stärke")), document(line(0, 0, 5, 0, "Stärke"), header=((9, "$DWGCODEPAGE"), (3, "ANSI_1252"))).decode().encode("cp1252"),
                 document(line(0, 0, 5, 0, r"St\U+00E4rke")), b"\xef\xbb\xbf" + document(line(0, 0, 5, 0, "Stärke")).replace(b"\n", b"\r\n")):
        assert read(data, layers=["STÄRKE"]).report["by_layer"] == {"Stärke": 1}


# ------------------------------------------------------------------------------------------ in the sketch


@pytest.fixture
def drawn(monkeypatch, tmp_path):
    """The sketch tool with a SolidWorks that takes down the curves it is told to draw."""
    from solidworks_mcp import registry
    from solidworks_mcp import tools_sketch as ts
    from solidworks_mcp.config import Settings

    log = []
    registry.configure(Settings(workspace=tmp_path, audit_enabled=False))
    monkeypatch.setattr(ts, "_curve", lambda sm, c: log.append(c) or c)
    monkeypatch.setattr(ts, "_strays", lambda seg, c: 0.0)
    return ts, tmp_path, log


def test_an_outline_goes_where_it_is_asked(drawn):
    ts, folder, log = drawn
    (folder / "slot.dxf").write_bytes(document(poly(SLOT, True, "CUT"), line(0, 0, 60, 0, "AXIS")))

    def draw(**kw):
        log.clear()
        copies = ts._copies(ts._with_drawing({"type": "dxf", "file": "slot.dxf", "layers": "CUT", **kw}), None, False)
        for e in copies:
            ts._add(None, None, e)
        return shapes.curves_box(log), ts._read_back(copies[0], log, copies)["dxf"]

    box, said = draw()
    assert box == pytest.approx((-5, -5, 45, 5)) and said["box"] == [-5, -5, 45, 5] and said["file"] == "slot.dxf" and said["other_layers"] == {"AXIS": 1}
    assert said["closed_outlines"] == 1 and said["by_layer"] == {"CUT": 1}
    assert draw(origin="corner", at=[10, 20])[0] == pytest.approx((10, 20, 60, 30))
    assert draw(origin="centre", at=[0, 0], angle=90, scale=2)[0] == pytest.approx((-10, -50, 10, 50))
    # mirrored copies: a slot off the axis is drawn twice, one on it once
    assert draw(at=[10, 20], mirror="left_right")[0] == pytest.approx((-55, 15, 55, 25)) and len(log) == 8
    assert draw(origin="center", at=[0, 20], mirror="left_right")[0] == pytest.approx((-25, 15, 25, 25)) and len(log) == 4
    (folder / "cross.dxf").write_bytes(document(line(-5, -5, 5, 5), entity("CIRCLE", g10=0, g20=9, g40=1)))
    assert draw(file="cross.dxf", layers=None, mirror="left_right") and len(log) == 4  # a slanted line through the axis is not its own mirror image
    turned = draw(at=[10, 20], angle=30, mirror="both")
    assert turned[0] == pytest.approx([-turned[0][2], -turned[0][3], turned[0][2], turned[0][3]]) and len(log) == 16
    arcs = [c for c in log if c[0] == "arc"]
    for c, other in zip(arcs[::2], arcs[1::2]):  # both ends of each slot still bulge outwards
        assert math.dist(shapes.curve_point(c, 0.5), shapes.curve_point(other, 0.5)) == pytest.approx(50)
    # half an outline that ends on the axis is closed by its mirror image, and the answer is about both; the size is that of the file
    (folder / "half.dxf").write_bytes(document(line(0, 0, 20, 0), line(20, 0, 20, 10), line(20, 10, 0, 10)))
    said = draw(file="half.dxf", layers=None, mirror="left_right")[1]
    assert (said["closed_outlines"], said["box"], said["size"], said.get("open_ends")) == (1, [-20, 0, 20, 10], [20, 10], None)
    assert draw(file="half.dxf", layers=None)[1]["open_ends"] == [[0, 0], [0, 10]]


@pytest.mark.parametrize("more,message", [
    ({"file": None}, "dxf needs file"), ({"layer": ["CUT"]}, "dxf does not know layer; it takes file, layers, units"), ({"layers": []}, "list of layer names"),
    ({"layers": [3]}, "list of layer names"), ({"file": "gone.dxf"}, "does not exist"), ({"file": "a.dwg"}, r"expected one of \.dxf"),
    ({"origin": [0, 0]}, "slot.dxf: origin is the point of the drawing"), ({"units": "yards?"}, "slot.dxf: units 'yards\\?' is not known"), ({"at": [5]}, r"dxf\.at: expected \[x, y\]"),
    ({"scale": 1e5}, r"reaches 4500 m away from the sketch origin"), ({"scale": "2"}, "scale is a number"),
])
def test_what_the_entity_refuses(drawn, more, message):
    ts, folder, log = drawn
    (folder / "slot.dxf").write_bytes(document(poly(SLOT)))
    with pytest.raises(SwError, match=message):
        for e in ts._copies(ts._with_drawing({"type": "dxf", "file": "slot.dxf", **more}), None, False):
            ts._add(None, None, e)
    assert not log


# ------------------------------------------------------------------------------------------ text along a curve


def _arc_points(r, start, turn, n=720):
    return [(r * math.cos(math.radians(start + turn * k / n)), r * math.sin(math.radians(start + turn * k / n))) for k in range(n + 1)]


def test_letters_stand_square_to_the_curve():
    quarter = _arc_points(30, 90, -90)  # clockwise over the top: the letters stand outside
    line = shapes.letter_line(quarter, False, 0)
    assert line[-1][0] == pytest.approx(15 * math.pi, rel=1e-5) and math.degrees(line[0][3] - line[-1][3]) == pytest.approx(90, abs=1e-3)
    x, y, angle = shapes.at_length(line, 7.5 * math.pi)
    assert (x, y, math.degrees(angle)) == pytest.approx((30 * math.sqrt(0.5), 30 * math.sqrt(0.5), -45), abs=1e-3)
    assert shapes.bend_to_letters(line, 0, 20) == (math.inf, pytest.approx(30, rel=1e-3))
    out = shapes.letter_line(quarter, False, 2)  # 2 mm outside it is longer
    assert out[-1][0] == pytest.approx(16 * math.pi, rel=1e-5) and out[360][1:3] == pytest.approx((32 * math.sqrt(0.5),) * 2, abs=1e-3)
    inner = shapes.letter_line(quarter[::-1], False, 5)  # the other way round the letters stand inside
    assert inner[-1][0] == pytest.approx(12.5 * math.pi, rel=1e-5) and shapes.bend_to_letters(inner, 0, 20)[0] == pytest.approx(25, rel=1e-3)
    straight = shapes.letter_line([(k * 0.1, 0.0) for k in range(1001)], False, 1)
    assert [shapes.at_length(straight, s) for s in (0, 25, 100)] == [pytest.approx((s, 1, 0)) for s in (0, 25, 100)] and shapes.bend_to_letters(straight, 0, 100) == (math.inf, math.inf)


def test_letters_round_a_closed_curve():
    ring = _arc_points(10, 0, 360)
    line = shapes.letter_line(ring, True, -1)
    total = line[-1][0]
    assert total == pytest.approx(22 * math.pi, rel=1e-5)
    assert shapes.at_length(line, total + 3, True) == pytest.approx(shapes.at_length(line, 3, True))
    assert shapes.at_length(line, -1, True)[:2] == pytest.approx((11 * math.cos(1 / 11), -11 * math.sin(1 / 11)), abs=1e-3)
    # an oval is tight at its ends only, also when the text runs over the place where the curve starts
    oval = shapes.letter_line([(40 * math.cos(t), 10 * math.sin(t)) for t in (2 * math.pi * k / 720 for k in range(721))], True, 0)
    assert shapes.bend_to_letters(oval, -2, 2, True)[0] == pytest.approx(10**2 / 40, rel=0.05)
    top = shapes.at_length(oval, oval[180][0], True)
    assert top[:2] == pytest.approx((0, 10), abs=1e-6) and shapes.bend_to_letters(oval, oval[180][0] - 2, oval[180][0] + 2, True)[0] > 100
    # letters further inside than the curve is wide have no room at all
    assert shapes.bend_to_letters(shapes.letter_line(ring, True, 12), 0, 1, True)[0] == 0


def test_text_goes_along_the_part_of_an_ellipse_that_is_drawn(fake):  # noqa: F811
    ts, sk = fake()
    c, a, b, s, e = [(x / 1000, y / 1000) for x, y in HALF]
    sk.segments = [FakeArc(1, c, s, e, 1, (a, b)), FakeArc(2, c, s, e, -1, (a, b)), FakeArc(3, c, a, a, 1, (a, b)), FakeArc(4, c, a, a, 1, (a, b))]
    sk.segments[3].pts = (None, None)  # SolidWorks need not have ends for a whole one
    for k, middle in ((0, (0, 0.01)), (1, (0, -0.01))):
        pts, closed = ts._curve_points(sk, f"seg:{k}")
        assert not closed and [*pts[0], *pts[len(pts) // 2], *pts[-1]] == pytest.approx([*s, *middle, *e]) and len(pts) > 300
    for k in (2, 3):
        pts, closed = ts._curve_points(sk, f"seg:{k}")
        assert closed and {round(1e3 * f(p[i] for p in pts), 6) + 0.0 for i in (0, 1) for f in (min, max)} == {-20, 20, -10, 10}


def test_which_text_follows_a_curve(drawn):
    ts, _, _ = drawn
    text = {"type": "text", "text": "A", "along": "seg@0,0"}
    assert ts._with_drawing(text) == {**text, "_along": {}} and "_along" not in text
    with pytest.raises(SwError, match="one of arc, along and angle"):
        ts._with_drawing({**text, "angle": 30})
    with pytest.raises(SwError, match="text: side, offset go with along"):
        ts._with_drawing({"type": "text", "text": "A", "at": [0, 0], "side": "below", "offset": 2})
    for more, message in (({"text": " "}, "non-empty"), ({"side": "left"}, "side 'above' or 'below'"), ({"offset": -1}, "at least 0"), ({"height": 0}, "above 0")):
        with pytest.raises(SwError, match=message):
            ts._text_along(None, None, {**text, **more})


# ------------------------------------------------------------------------------------------ profiles with parts of ellipses


def test_profiles_with_parts_of_ellipses(fake, monkeypatch):  # noqa: F811
    from solidworks_mcp import tools_features as tf

    ts, sk = fake()
    monkeypatch.setattr(tf, "SW", ts.SW)

    def lies_on(seg, tangent):
        """The segment with the curve it lies on, whose direction is asked for at a point."""
        curve = type("Curve", (), {"GetClosestPointOn": lambda self, *p: [*p, p], "Evaluate2": lambda self, p, n: [*p, *tangent(*p[:2]), 0.0]})()
        seg.GetCurve, seg.GetSketch = lambda: curve, lambda: sk
        return seg

    c, a, b, *_ = [(x / 1000, y / 1000) for x, y in HALF]
    oval = lambda s, e, ident=1: lies_on(FakeArc(ident, c, s, e, 1, (a, b)), lambda x, y: (-y * 2, x / 2))  # noqa: E731
    sk.segments = [oval((0.02, 0), (-0.02, 0)), sk._new("line", (-0.02, 0, 0), (0.02, 0, 0))]
    points = tf._outline(sk)
    assert min(p[1] for p in points) == pytest.approx(0, abs=1e-12) and max(p[1] for p in points) == pytest.approx(0.01)
    # a quarter of the ellipse and a line on from its top: the outside is above, and the middle of the quarter lies furthest out
    line_ = lies_on(sk._new("line", (0, 0.01, 0), (-0.03, 0.01, 0)), lambda x, y: (-1, 0))
    sk.segments = [oval((0.02, 0), (0, 0.01)), line_]
    at, out = tf._outward(sk)
    assert at == pytest.approx([0.02 * math.sqrt(0.5), 0.01 * math.sqrt(0.5)]) and out == pytest.approx([1 / math.sqrt(5), 2 / math.sqrt(5)])
    # nothing is open about a whole one, nor about two circles
    sk.segments = [oval(a, a)]
    assert tf._outward(sk) is None
    sk.segments = [lies_on(FakeSegment(k, "circle", FakePoint(k, x, 0), radius=0.003), lambda x, y: (1, 0)) for k, x in ((5, 0.02), (6, -0.02))]
    for seg in sk.segments:
        seg.GetRotationDir = lambda: 1
    assert tf._outward(sk) is None
