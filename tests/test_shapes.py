"""Pure geometry behind the sketch tool, the design guide and the bundled materials (no SolidWorks needed)."""

import math
import xml.etree.ElementTree as ET

import guard  # noqa: F401 - no test connects to SolidWorks
import pytest

from solidworks_mcp import shapes
from solidworks_mcp.errors import SwError


def _closed(items, tol: float = 1e-9) -> bool:
    """Every item starts where the previous one ended (lines and arcs alike)."""
    ends = []
    for it in items:
        if it[0] == "line":
            ends.append(((it[1], it[2]), (it[3], it[4])))
        else:
            ends.append(((it[3], it[4]), (it[5], it[6])))
    return all(math.dist(ends[i][1], ends[(i + 1) % len(ends)][0]) < tol for i in range(len(ends)))


def test_rounded_square_is_tangent_and_closed():
    pts = [(0, 0), (10, 0), (10, 10), (0, 10)]
    items = shapes.rounded_path(pts, [2] * 4, closed=True)
    assert [i[0] for i in items].count("arc") == 4 and [i[0] for i in items].count("line") == 4
    assert _closed(items)
    arc = next(i for i in items if i[0] == "arc")
    cx, cy, sx, sy, ex, ey, d = arc[1:]
    assert math.dist((cx, cy), (sx, sy)) == pytest.approx(2) and math.dist((cx, cy), (ex, ey)) == pytest.approx(2)
    assert d == 1  # counterclockwise outline gives counterclockwise fillets
    lines = [i for i in items if i[0] == "line"]
    assert all(math.dist(i[1:3], i[3:5]) == pytest.approx(6) for i in lines)


def test_rounded_path_mixed_radii_and_sharp_corner():
    items = shapes.rounded_path([(0, 0), (20, 0), (20, 10), (0, 10)], [0, 3, 3, 0], closed=True)
    assert [i[0] for i in items].count("arc") == 2
    assert _closed(items)


def test_rounded_open_polyline_keeps_ends():
    items = shapes.rounded_path([(0, 0), (10, 0), (10, 10)], [0, 4, 0], closed=False)
    assert items[0][0] == "line" and items[0][1:3] == (0, 0)
    assert items[-1][0] == "line" and items[-1][3:5] == (10, 10)


def test_rounded_path_rejects_oversized_radius():
    with pytest.raises(SwError, match="too large"):
        shapes.rounded_path([(0, 0), (4, 0), (4, 4), (0, 4)], [3] * 4, closed=True)


@pytest.mark.parametrize("radii,closed", [
    ([0, 6, 0, 0], True),
    ([0, 6, 3, 0], True),
    ([0, 6, 3, 0], False),
    ([0, 6, 4, 0], True),
    ([2, 2, 2, 2], True),
])
def test_rounded_path_unequal_radii_fit_shared_segments(radii, closed):
    pts = [(0, 0), (10, 0), (10, 10), (0, 10)]
    items = shapes.rounded_path(pts, radii, closed)
    expected_radii = [r for i, r in enumerate(radii) if r and (closed or 0 < i < len(pts) - 1)]
    arcs = [it for it in items if it[0] == "arc"]
    assert len(arcs) == len(expected_radii)
    for arc, radius in zip(arcs, expected_radii):
        assert math.dist(arc[1:3], arc[3:5]) == pytest.approx(radius)
        assert math.dist(arc[1:3], arc[5:7]) == pytest.approx(radius)
    if closed:
        assert _closed(items)
    else:
        ends = [(it[1:3], it[3:5]) if it[0] == "line" else (it[3:5], it[5:7]) for it in items]
        assert ends[0][0] == pts[0] and ends[-1][1] == pts[-1]
        assert all(math.dist(a[1], b[0]) < 1e-9 for a, b in zip(ends, ends[1:]))


@pytest.mark.parametrize("radii,closed", [
    ([0, 6, 5, 0], True),
    ([0, 11, 0, 0], True),
    ([0, 6, 5, 0], False),
    ([6, 0, 0, 5], True),
])
def test_rounded_path_rejects_overlapping_corner_setbacks(radii, closed):
    pts = [(0, 0), (10, 0), (10, 10), (0, 10)]
    with pytest.raises(SwError, match="too large"):
        shapes.rounded_path(pts, radii, closed)


def test_rounded_path_large_radius_beside_sharp_corners():
    # one corner may take more than half of its sides when its neighbours leave it the room
    items = shapes.rounded_path([(0, 0), (10, 0), (10, 10), (0, 10)], [0, 6, 0, 0], closed=True)
    assert [i[0] for i in items] == ["line", "arc", "line", "line", "line"]
    assert items[0][1:] == pytest.approx((0, 0, 4, 0))  # straight up to the tangent point, 6 before the corner
    assert items[1][1:] == pytest.approx((4, 6, 4, 0, 10, 6, 1))  # centre, start, end, counterclockwise
    assert items[2][1:] == pytest.approx((10, 6, 10, 10))


def test_rounded_path_arcs_that_use_up_a_side_meet():
    items = shapes.rounded_path([(0, 0), (10, 0), (10, 10), (0, 10)], [0, 6, 4, 0], closed=True)
    assert [i[0] for i in items] == ["line", "arc", "arc", "line", "line"]  # no line of no length between the arcs
    assert items[1][5:7] == pytest.approx((10, 6)) and items[2][3:5] == pytest.approx((10, 6))
    assert items[2][1:3] == pytest.approx((6, 6)) and items[2][5:7] == pytest.approx((6, 10))


@pytest.mark.parametrize("size", [0.001, 1.0, 1000.0, 1e6])
def test_rounded_path_exact_fit_in_any_unit_and_place(size):
    # a slot outline: the end radius is half the width, so the two arcs at each end use the short side up exactly.
    # In metres or millimetres, turned any way and far from the origin, the arcs meet and the outline closes.
    w, h = 9 * size, 5 * size
    for k in range(60):
        a = 0.1 + 0.11 * k
        ex, ey = (math.cos(a), math.sin(a)), (-math.sin(a), math.cos(a))
        ox, oy = 3.3 * size * k, -7.1 * size * k
        pts = [(ox + x * ex[0] + y * ey[0], oy + x * ex[1] + y * ey[1]) for x, y in ((0, 0), (w, 0), (w, h), (0, h))]
        items = shapes.rounded_path(pts, [h / 2] * 4, closed=True)
        assert [i[0] for i in items] == ["arc", "line", "arc", "arc", "line", "arc"], (size, k)
        assert _closed(items, tol=1e-9 * 500 * size)


def test_rounded_path_room_goes_by_tangent_length_not_radius():
    # at a 60 degree corner the arc reaches radius / tan(30 deg) = 1.73 radii along each side
    tri = [(0, 0), (10, 0), (5, 5 * math.sqrt(3))]
    items = shapes.rounded_path(tri, [5, 0, 0], closed=True)  # 8.66 of each 10 long side
    assert [i[0] for i in items] == ["arc", "line", "line", "line"]
    assert items[0][1:] == pytest.approx((5 * math.sqrt(3), 5, 2.5 * math.sqrt(3), 7.5, 5 * math.sqrt(3), 0, 1))
    with pytest.raises(SwError, match="too large"):
        shapes.rounded_path(tri, [3, 3, 0], closed=True)  # 5.2 + 5.2 of a 10 long side, though 3 + 3 is well under 10
    # at 120 degrees it reaches only 0.58 radii: R17 fits a hexagon with 10 long sides beside sharp corners
    hexagon = [(10 * math.cos(k * math.pi / 3), 10 * math.sin(k * math.pi / 3)) for k in range(6)]
    items = shapes.rounded_path(hexagon, [17, 0] * 3, closed=True)
    assert [i[0] for i in items].count("arc") == 3 and _closed(items)
    arc = items[0]
    assert math.dist(arc[1:3], arc[3:5]) == pytest.approx(17) and math.dist(arc[3:5], hexagon[0]) == pytest.approx(17 / math.sqrt(3))
    with pytest.raises(SwError, match="too large"):
        shapes.rounded_path(hexagon, [9] * 6, closed=True)  # 5.2 + 5.2 again


def test_rounded_path_error_names_the_corners_and_the_room():
    sq = [(0, 0), (10, 0), (10, 10), (0, 10)]
    with pytest.raises(SwError, match=r"Corner radii 6 at point 1 and 5 at point 2 are too large: their arcs need 6 \+ 5 of the "
                                      r"segment between them, which is 10 long\."):
        shapes.rounded_path(sq, [0, 6, 5, 0], closed=True)
    # a sharp neighbour is not blamed
    with pytest.raises(SwError, match=r"Corner radius 11 at point 1 is too large: its arc needs 11 of the segment to point 0, "
                                      r"which is 10 long\."):
        shapes.rounded_path(sq, [0, 11, 0, 0], closed=True)
    # lengths come back in the unit asked for: metres in, millimetres out
    metres = [(x / 1000, y / 1000) for x, y in sq]
    with pytest.raises(SwError, match=r"radii 6 at point 1 and 5 at point 2 .* need 6 \+ 5 .* which is 10 long"):
        shapes.rounded_path(metres, [0, 0.006, 0.005, 0], closed=True, unit=0.001)


@pytest.mark.parametrize("code,thickness", [("0012", 0.12), ("2412", 0.12), ("4415", 0.15)])
def test_naca4_thickness_and_ends(code, thickness):
    up, lo = shapes.naca_section(code, 80)
    assert up[0] == pytest.approx((0, 0)) and lo[0] == pytest.approx((0, 0))
    assert up[-1][0] == pytest.approx(1, abs=1e-3)
    t = max(u[1] - v[1] for u, v in zip(up, lo))
    assert t == pytest.approx(thickness, rel=0.03)


def test_naca_symmetric_and_cambered():
    up, lo = shapes.naca_section("0012")
    assert all(u[1] == pytest.approx(-v[1]) for u, v in zip(up, lo))
    up, lo = shapes.naca_section("4412")
    assert max(u[1] for u in up) > -min(v[1] for v in lo)  # camber lifts the section


@pytest.mark.parametrize("bad", ["12", "abcd", "0000", "4012"])
def test_naca_rejects_bad_codes(bad):
    with pytest.raises(SwError):
        shapes.naca_section(bad)


def test_airfoil_loop_scale_rotation():
    loop = shapes.airfoil_loop("0012", chord=100, origin=(10, 5), angle_deg=90)
    xs = [p[0] for p in loop]
    ys = [p[1] for p in loop]
    assert min(ys) == pytest.approx(5, abs=0.5) and max(ys) == pytest.approx(105, abs=0.5)  # chord now along +Y
    assert max(xs) - min(xs) == pytest.approx(12, rel=0.05)


def test_mirror_expansion():
    e = {"type": "circle", "center": [90, 70], "diameter": 30, "mirror": "both"}
    out = shapes.expand_mirror(e)
    assert sorted(tuple(o["center"]) for o in out) == [(-90, -70), (-90, 70), (90, -70), (90, 70)]
    assert all("mirror" not in o for o in out)
    arc = shapes.mirrored({"type": "arc", "center": [0, 0], "start": [1, 0], "end": [0, 1], "direction": "ccw"}, -1, 1)
    assert arc["direction"] == "cw" and arc["start"] == [-1, 0]
    bc = shapes.mirrored({"type": "bolt_circle", "center": [5, 5], "start_angle": 45}, -1, 1)
    assert bc["start_angle"] == 135
    with pytest.raises(SwError):
        shapes.expand_mirror({"type": "circle", "center": [0, 0], "mirror": "sideways"})


def test_design_guide_topics():
    from solidworks_mcp import tools_guide

    for t in tools_guide.TOPICS:
        text = tools_guide.design_guide(t)
        assert len(text) > 500 and chr(0x2014) not in text and chr(0x2013) not in text
    assert "43.13" in tools_guide.design_guide("multirotor")  # 30.5 mm stack as a bolt circle
    assert "ISO 273" in tools_guide.design_guide("fasteners")


def test_bundled_material_database():
    from solidworks_mcp.tools_doc import BUNDLED_DB

    root = ET.fromstring(BUNDLED_DB.read_bytes())
    names = {m.get("name"): m for m in root.iter("material")}
    cfrp = names["CFRP plate quasi-isotropic (generic)"]
    assert float(cfrp.find("physicalproperties/DENS").get("value")) == pytest.approx(1550)
    assert all(n.endswith("(generic)") for n in names)
    assert len(names) >= 8


def test_distances_for_picking_sketch_segments():
    assert shapes.dist_to_line((5, 3), (0, 0), (10, 0)) == pytest.approx(3)
    assert shapes.dist_to_line((-4, 3), (0, 0), (10, 0)) == pytest.approx(5)  # beyond the end point
    assert shapes.dist_to_arc((0, 6), (0, 0), 5) == pytest.approx(1)  # full circle
    # quarter arc from (5,0) counterclockwise to (0,5): a point at 225 degrees is nearest an end point
    p = (-5 / math.sqrt(2), -5 / math.sqrt(2))
    assert shapes.dist_to_arc(p, (0, 0), 5, (5, 0), (0, 5)) == pytest.approx(math.dist(p, (5, 0)))
    assert shapes.dist_to_arc((0, 4), (0, 0), 5, (5, 0), (0, 5)) == pytest.approx(1)
    # the same end points clockwise cover the other three quarters
    assert shapes.dist_to_arc(p, (0, 0), 5, (5, 0), (0, 5), ccw=False) == pytest.approx(0)
    assert shapes.dist_to_polyline((1, 1), [(0, 0), (2, 0), (2, 2)]) == pytest.approx(1)


def test_frame_chains():
    sq = [((0, 0), (1, 0)), ((1, 0), (1, 1)), ((1, 1), (0, 1)), ((0, 1), (0, 0))]
    assert [sorted(c) for c in shapes.chains(sq)] == [[0, 1, 2, 3]]  # a closed loop is one chain
    branched = sq + [((0, 0), (0, -1))]
    parts = sorted(sorted(c) for c in shapes.chains(branched))
    assert sum(len(c) for c in parts) == 5 and [4] in parts  # the branch is its own chain
    assert all(len(set(c)) == len(c) for c in parts)
    open_l = [((0, 0), (1, 0)), ((1, 0), (1, 1))]
    assert [sorted(c) for c in shapes.chains(open_l)] == [[0, 1]]


def test_rounded_path_3d_bends():
    pts = [(0, 0, 0), (100, 0, 0), (100, 0, 80), (100, 60, 80)]
    items = shapes.rounded_path_3d(pts, [0, 10, 10, 0])
    arcs = [it for it in items if it[0] == "arc"]
    assert len(arcs) == 2 and [it[0] for it in items] == ["line", "arc", "line", "arc", "line"]
    s, m, e = arcs[0][1:]
    assert s == pytest.approx((90, 0, 0)) and e == pytest.approx((100, 0, 10))  # tangent points r back from the corner
    centre = (90, 0, 10)
    assert all(math.dist(q, centre) == pytest.approx(10) for q in (s, m, e))
    # consecutive items join up
    ends = [(it[1], it[2]) if it[0] == "line" else (it[1], it[3]) for it in items]
    assert all(math.dist(ends[i][1], ends[i + 1][0]) < 1e-9 for i in range(len(ends) - 1))
    with pytest.raises(SwError):
        shapes.rounded_path_3d([(0, 0, 0), (5, 0, 0), (5, 5, 0)], [0, 10, 0])


def test_rounded_path_3d_bends_share_a_leg():
    pts = [(0, 0, 0), (100, 0, 0), (100, 0, 80), (100, 60, 80)]
    items = shapes.rounded_path_3d(pts, [0, 60, 10, 0])  # 60 + 10 of the 80 long leg
    assert [it[0] for it in items] == ["line", "arc", "line", "arc", "line"]
    s, m, e = items[1][1:]
    assert s == pytest.approx((40, 0, 0)) and e == pytest.approx((100, 0, 60))
    assert all(math.dist(q, (40, 0, 60)) == pytest.approx(60) for q in (s, m, e))
    assert items[2][1] == pytest.approx((100, 0, 60)) and items[2][2] == pytest.approx((100, 0, 70))
    s, m, e = items[3][1:]
    assert s == pytest.approx((100, 0, 70)) and e == pytest.approx((100, 10, 80))
    assert all(math.dist(q, (100, 10, 70)) == pytest.approx(10) for q in (s, m, e))
    # 60 + 20 use the leg up: the bends meet
    assert [it[0] for it in shapes.rounded_path_3d(pts, [0, 60, 20, 0])] == ["line", "arc", "arc", "line"]
    with pytest.raises(SwError, match=r"Bend radii 60 at point 1 and 25 at point 2 are too large: their arcs need 60 \+ 25 of the "
                                      r"segment between them, which is 80 long\."):
        shapes.rounded_path_3d(pts, [0, 60, 25, 0])
    # a closed run: every leg is shared by the bends at its two ends
    loop = [(0, 0, 0), (100, 0, 0), (100, 0, 80), (0, 0, 80)]
    assert [it[0] for it in shapes.rounded_path_3d(loop, [50, 30, 50, 30], closed=True)].count("arc") == 4
    with pytest.raises(SwError, match="Bend radii 50 at point 0 and 60 at point 1"):
        shapes.rounded_path_3d(loop, [50, 60, 20, 30], closed=True)


def test_arrange_dimensions_stacks_by_size():
    outline = (0, 0, 100, 50)
    # spans: short 10..30, mid 10..50 (overlaps short), side 70..90 (clear of both), long 0..100
    dims = [("long", 100, (50, 70), False), ("short", 20, (20, 52), False), ("mid", 40, (30, 90), False), ("side", 20, (80, 60), False),
            ("right", 50, (130, 25), True), ("thick", 10, (104, -8), True), ("inside", 8, (40, 20), False)]
    pos = shapes.arrange_dimensions(dims, outline, 8)
    assert pos["short"] == (20, 58) and pos["side"] == (80, 58)  # share the first row
    assert pos["mid"] == (30, 66) and pos["long"] == (50, 74)
    assert pos["thick"] == (108, -8) and pos["right"] == (108, 25)  # vertical: right of the view; no overlap in y, one row
    assert "inside" not in pos


def test_arrange_dimensions_wide_text_widens_columns():
    # horizontal text 12 mm wide on vertical dimensions: columns 14 mm apart instead of 8
    dims = [("a", 30, (110, 25), True, 12.0), ("b", 40, (115, 25), True, 12.0)]
    pos = shapes.arrange_dimensions(dims, (0, 0, 100, 50), 8, clearance=2)
    assert pos["a"] == (114, 25) and pos["b"] == (128, 25)


def test_arrange_dimensions_squeezes_into_room():
    dims = [("a", 30, (110, 25), True, 12.0), ("b", 40, (115, 25), True, 12.0)]
    pos = shapes.arrange_dimensions(dims, (0, 0, 100, 50), 8, clearance=2, room={"right": 30})
    assert pos["a"] == (109, 25) and pos["b"] == (118, 25)  # (30 - 12) / 2 = 9 mm columns
    tight = shapes.arrange_dimensions(dims, (0, 0, 100, 50), 8, clearance=2, room={"right": 10})
    assert tight["b"] == (116, 25)  # never closer than the spacing


def test_arrange_dimensions_uses_the_opposite_side_of_a_full_one():
    # four sizes from one origin need four rows of 8 mm above the view, where there are 20 mm
    dims = [(f"d{n}", n, (n / 2, 60), False, 3.5) for n in (10, 20, 30, 40)]
    pos = shapes.arrange_dimensions(dims, (0, 0, 100, 50), 8, room={"top": 20, "bottom": 60})
    assert pos == {"d10": (5, 58), "d20": (10, 66), "d30": (15, -8), "d40": (20, -16)}
    assert shapes.arrange_dimensions([(n, s, pos[n], v, d) for n, s, _, v, d in dims], (0, 0, 100, 50), 8, room={"top": 20, "bottom": 60}) == pos
    full = shapes.arrange_dimensions(dims, (0, 0, 100, 50), 8, room={"top": 20, "bottom": 9})  # no room below for even one
    assert full["d40"] == (20, 82)


def test_arrange_dimensions_hands_over_into_spare_room_only():
    dims = [(f"d{n}", n, (n / 2, 60), False, 3.5) for n in (10, 20, 30, 40)]
    ask = lambda spare: shapes.arrange_dimensions(dims, (0, 0, 100, 50), 8, room={"top": 20, "bottom": 60}, spare={"top": 9, "bottom": spare})
    assert ask(9) == {"d10": (5, 58), "d20": (10, 66), "d30": (15, 74), "d40": (20, 82)}  # rows of another view stand below: all stay
    assert ask(60) == ask(20) == {"d10": (5, 58), "d20": (10, 66), "d30": (15, -8), "d40": (20, -16)}  # what is spare above does not matter
    deep = [("a", 30, (-9, 25), True, 12.0), ("b", 40, (-9, 25), True, 12.0)]
    pos = shapes.arrange_dimensions(deep, (0, 0, 100, 50), 8, clearance=2, room={"left": 15, "right": 60}, spare={"left": 15, "right": 22})
    assert pos == {"a": (-8, 25), "b": (110, 25)}  # rows of 14 mm would take its text 20 mm out, nearly to what stands there


def test_arrange_dimensions_leaves_a_deep_text_where_its_line_fits():
    # a text 12 mm long that reads across its vertical line reaches 6 mm to either side of it: 8 + 6 mm of the 15
    dims = [("height", 40, (-9, 20), True, 12.0)]
    assert shapes.arrange_dimensions(dims, (0, 0, 100, 50), 8, room={"left": 15, "right": 60}) == {"height": (-8, 20)}
    assert shapes.arrange_dimensions(dims, (0, 0, 100, 50), 8, room={"left": 13, "right": 60}) == {"height": (112, 20)}  # no room, so the other side


def test_arrange_dimensions_takes_the_span_given():
    dims = [("left", 45, (-22, 60), False, 0.0, (-45, 0)), ("right", 10, (18, 60), False, 0.0, (0, 23)), ("under", 20, (10, 60), False, 0.0, (0, 20))]
    pos = shapes.arrange_dimensions(dims, (-60, 0, 60, 50), 8)  # the text of the short one stands beside it
    assert pos == {"right": (18, 58), "under": (10, 66), "left": (-22, 58)}


def test_tolerance_stack_worst_case_and_rss():
    # gap = housing 50 +0.1/-0 minus two parts 20 +-0.05 and 29.8 +0/-0.1
    r = shapes.tolerance_stack([(50, 0.1, 0.0, 1), (20, 0.05, 0.05, -1), (29.8, 0.0, 0.1, -1)])
    assert r["nominal"] == pytest.approx(0.2)
    assert r["worst_case"] == pytest.approx((0.15, 0.45))  # tightest: 50 - 20.05 - 29.8; loosest: 50.1 - 19.95 - 29.7
    half = math.sqrt(0.05 ** 2 + 0.05 ** 2 + 0.05 ** 2)
    assert r["rss"] == pytest.approx((0.3 - half, 0.3 + half))


def test_order_chain():
    # an arc a->b, then a line given backwards c->b, then a line c->d
    ends = [((0, 0), (1, 0)), ((2, 0), (1, 0)), ((2, 0), (3, 1))]
    assert shapes.order_chain(ends) == [(0, False), (1, True), (2, False)]
    assert shapes.order_chain([((5, 5), (6, 6))]) == [(0, False)]
    with pytest.raises(SwError):
        shapes.order_chain([((0, 0), (1, 0)), ((5, 5), (6, 6))])  # two separate pieces
    with pytest.raises(SwError):
        shapes.order_chain([((0, 0), (1, 0)), ((1, 0), (2, 0)), ((1, 0), (1, 1))])  # a branch


def test_section_properties_match_hand_calculations():
    # rectangular tube 50 x 30 x 3: (50*30^3 - 44*24^3) / 12
    s = shapes.section_properties("rect_tube", [50, 30, 3])
    assert s["area"] == pytest.approx(50 * 30 - 44 * 24)
    assert s["ixx"] == pytest.approx((50 * 30**3 - 44 * 24**3) / 12)
    assert s["iyy"] == pytest.approx((30 * 50**3 - 24 * 44**3) / 12)
    assert s["ixy"] == pytest.approx(0, abs=1e-6) and s["centroid"] == pytest.approx((0, 0), abs=1e-9)
    t = shapes.section_properties("round_tube", [40, 2])
    assert t["ixx"] == pytest.approx(math.pi * (40**4 - 36**4) / 64) and t["imin"] == pytest.approx(t["ixx"])
    # equal angle 50 x 50 x 5: centroid 14.34 from the heel, Ix 112,503 mm^4 (tables with root radius: 11.0 cm^4), principal axes at 45 deg
    a = shapes.section_properties("angle", [50, 50, 5])
    assert a["area"] == pytest.approx(475)
    cx = (50 * 5 * 25 + 45 * 5 * 2.5) / 475
    assert a["centroid"] == pytest.approx((cx, cx))
    ix = 50 * 5**3 / 12 + 250 * (2.5 - cx) ** 2 + 5 * 45**3 / 12 + 225 * (27.5 - cx) ** 2
    assert a["ixx"] == pytest.approx(ix) and a["iyy"] == pytest.approx(ix)
    assert abs(a["principal_angle"]) == pytest.approx(45)
    assert a["imax"] + a["imin"] == pytest.approx(2 * ix) and a["imin"] < ix
    # channel 100 x 50 x 5 is symmetric about x
    c = shapes.section_properties("channel", [100, 50, 5])
    assert c["centroid"][1] == pytest.approx(0, abs=1e-9) and c["ixy"] == pytest.approx(0, abs=1e-6)
    assert c["ixx"] == pytest.approx((50 * 100**3 - 45 * 90**3) / 12)
    with pytest.raises(SwError):
        shapes.section_properties("round_tube", [10, 5])


def test_member_check_cantilever_and_buckling():
    s = shapes.section_properties("flat_bar", [20, 10])  # bending about x: I = 20*10^3/12, c = 5
    i = 20 * 10**3 / 12
    r = shapes.member_check(s, 500, "cantilever", "point", 100, "y", 0, 70000, 270, 310, 1.0, 1.5)
    assert r["bending_moment"] == pytest.approx(50000)
    assert r["bending_stress"] == pytest.approx(50000 * 5 / i)
    assert r["deflection"] == pytest.approx(100 * 500**3 / (3 * 70000 * i))
    assert r["ms_yield"] == pytest.approx(270 / r["max_stress"] - 1)
    assert r["ms_ultimate"] == pytest.approx(310 / (1.5 * r["max_stress"]) - 1)
    # simply supported uniform load in x uses Iyy
    u = shapes.member_check(s, 1000, "simply_supported", "distributed", 1000, "x", 0, 70000, 270, None, 1.0, 1.5)
    iy = 10 * 20**3 / 12
    assert u["bending_stress"] == pytest.approx(1000 * 1000 / 8 * 10 / iy)
    assert u["deflection"] == pytest.approx(5 * 1000 * 1000**3 / (384 * 70000 * iy))
    # pinned slender column buckles elastically (Euler); a short one by Johnson below the yield stress
    t = shapes.section_properties("round_tube", [25, 1.5])
    long = shapes.member_check(t, 2000, "simply_supported", "point", 0, "y", -2000, 70000, 270, None, 1.0, 1.5)
    assert long["buckling_mode"] == "euler"
    assert long["critical_load"] == pytest.approx(math.pi**2 * 70000 * t["imin"] / 2000**2)
    assert long["ms_buckling"] == pytest.approx(long["critical_load"] / 3000 - 1)
    short = shapes.member_check(t, 200, "fixed_fixed", "point", 0, "y", -2000, 70000, 270, None, 1.0, 1.5)
    assert short["buckling_mode"] == "johnson" and short["critical_load"] < 270 * t["area"]
    # combined: axial tension adds to the bending stress on the tension side
    c = shapes.member_check(s, 500, "cantilever", "point", 100, "y", 2000, 70000, 270, None, 1.0, 1.5)
    assert c["max_stress"] == pytest.approx(r["bending_stress"] + 2000 / 200)
    assert "ms_buckling" not in c


def test_member_check_unsymmetric_angle_deflects_more():
    a = shapes.section_properties("angle", [50, 50, 5])
    r = shapes.member_check(a, 1000, "cantilever", "point", 100, "y", 0, 70000, 270, None, 1.0, 1.5)
    # an angle loaded along a leg bends about both principal axes: stiffer than Imin, softer than Ixx alone
    naive = 100 * 1000**3 / (3 * 70000 * a["ixx"])
    assert naive < r["deflection"] < 100 * 1000**3 / (3 * 70000 * a["imin"])


def test_formula_stack_matches_linear_chain_and_simulates():
    chain = {"a": (50, 0.1, 0.0, "normal"), "b": (20, 0.05, 0.05, "normal"), "c": (29.8, 0.0, 0.1, "normal")}
    r = shapes.formula_stack("a - b - c", chain, samples=40000, seed=3)
    lin = shapes.tolerance_stack([(50, 0.1, 0.0, 1), (20, 0.05, 0.05, -1), (29.8, 0.0, 0.1, -1)])
    assert r["nominal"] == pytest.approx(lin["nominal"]) and r["mean"] == pytest.approx(lin["mean"])
    assert r["worst_case"] == pytest.approx(lin["worst_case"]) and r["rss"] == pytest.approx(lin["rss"])
    assert r["sensitivity"] == pytest.approx({"a": 1, "b": -1, "c": -1})
    # each band is +/-3 sigma, so the simulated spread is the RSS of the thirds
    assert r["monte_carlo"]["std"] == pytest.approx(math.sqrt(3 * 0.05**2) / 3, rel=0.03)
    assert r["monte_carlo"]["mean"] == pytest.approx(lin["mean"], abs=5e-4)  # about 3.5 standard errors


def test_formula_stack_nonlinear_sensitivities_and_yield():
    # reach of a 100 mm link at 30 deg: x = L cos(t)
    r = shapes.formula_stack("L * cos(radians(t))", {"L": (100, 0.2, 0.2, "normal"), "t": (30, 0.5, 0.5, "uniform")},
                             samples=20000, requirement=(86.0, 87.2))
    assert r["nominal"] == pytest.approx(100 * math.cos(math.radians(30)))
    assert r["sensitivity"]["L"] == pytest.approx(math.cos(math.radians(30)), rel=1e-6)
    assert r["sensitivity"]["t"] == pytest.approx(-100 * math.sin(math.radians(30)) * math.pi / 180, rel=1e-3)
    assert 0 < r["monte_carlo"]["inside_fraction"] <= 1
    lo, hi = r["worst_case"]
    assert lo <= r["monte_carlo"]["p00135"] and r["monte_carlo"]["p99865"] <= hi  # the corners bound the simulation


def test_formula_refuses_code():
    for bad in ("__import__('os').system('x')", "a.real", "[a for a in b]", "open('f')", "a if b else c"):
        with pytest.raises(SwError):
            shapes.formula(bad, ["a", "b", "c"])
    with pytest.raises(SwError, match="Unknown name"):
        shapes.formula("a + z", ["a"])
    assert shapes.formula("hypot(a, b) + pi * 0", ["a", "b"])({"a": 3, "b": 4}) == pytest.approx(5)
