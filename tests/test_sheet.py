"""What a drawing sheet check, texts with leaders, notes, weld symbols and views need that no SolidWorks is asked for."""

from __future__ import annotations

import math
import random

import pytest

from solidworks_mcp import shapes
from solidworks_mcp import tools_check as tc
from solidworks_mcp import tools_drawing as td
from solidworks_mcp.errors import SwError


def _leaders(items, spots, outline):
    """Leader from each feature to the near side of its text, and the text's box."""
    out = []
    for name, feature, w, h in items:
        if name in spots:
            x, y = spots[name]
            out.append((feature, (x if x > outline[2] else x + w, y + h / 2), (x, y, x + w, y + h)))
    return out


def _clear(items, spots, outline):
    lines = _leaders(items, spots, outline)
    pairs = [(a, b) for i, a in enumerate(lines) for b in lines[:i]]
    assert not any(shapes.lines_cross(a[0], a[1], b[0], b[1]) for a, b in pairs)
    assert not any(a[2][0] < b[2][2] and b[2][0] < a[2][2] and a[2][1] < b[2][3] - 1e-9 and b[2][1] < a[2][3] - 1e-9 for a, b in pairs)


def test_labels_stand_in_the_order_of_their_features():
    outline, area = (0.0, 0.0, 0.1, 0.04), (-0.05, -0.05, 0.2, 0.09)
    items = [(n, (x, y), 0.02, 0.004) for n, x, y in (("mid", 0.09, 0.02), ("low", 0.08, 0.01), ("high", 0.085, 0.03), ("west", 0.02, 0.02))]
    spots = shapes.place_labels(items, outline, area, [])
    assert spots == {"low": pytest.approx((0.11, 0.008)), "mid": pytest.approx((0.11, 0.018)), "high": pytest.approx((0.11, 0.028)), "west": pytest.approx((-0.03, 0.018))}
    level = [("near", (0.09, 0.02), 0.02, 0.004), ("far", (0.06, 0.02), 0.02, 0.004)]  # two at the same height share it out
    spots = shapes.place_labels(level, outline, area, [])
    _clear(level, spots, outline)
    assert sorted(y for _, y in spots.values()) == pytest.approx([0.0145, 0.0215])


def test_labels_go_where_there_is_room():
    outline, area = (0.0, 0.0, 0.1, 0.04), (-0.05, -0.05, 0.2, 0.09)
    item = ("a", (0.09, 0.02), 0.02, 0.004)
    assert shapes.place_labels([item], outline, area, [(0.105, 0.0, 0.15, 0.04)])["a"][0] == pytest.approx(-0.03)  # a view stands on the right
    assert shapes.place_labels([item], outline, area, [(0.105, 0.03, 0.15, 0.06)])["a"] == pytest.approx((0.11, 0.018))  # only above
    assert shapes.place_labels([item], outline, (-0.02, -0.05, 0.12, 0.09), []) == {}  # neither side is wide enough
    crowd = [(str(i), (0.09 - i * 0.001, 0.02), 0.02, 0.01) for i in range(16)]  # eleven texts, 13 mm apart, fit into the 140 mm of a side
    spots = shapes.place_labels(crowd, outline, area, [])
    _clear(crowd, spots, outline)
    assert len(spots) == 16 and sum(x < 0 for x, _ in spots.values()) == 5 and spots["15"][0] < 0


def test_labels_of_random_views_never_cross():
    rnd = random.Random(4)
    outline, area = (0.1, 0.1, 0.22, 0.18), (0.04, 0.08, 0.28, 0.2)
    total = left_out = 0
    for _ in range(300):
        items = [(str(i), (rnd.uniform(0.1, 0.22), rnd.uniform(0.1, 0.18)), rnd.uniform(0.012, 0.04), rnd.choice((0.0035, 0.007, 0.0105))) for i in range(rnd.randint(2, 12))]
        spots = shapes.place_labels(items, outline, area, [])
        _clear(items, spots, outline)
        total, left_out = total + len(items), left_out + len(items) - len(spots)
    assert total > 1500 and left_out == 0


def test_texts_spread_with_the_least_move():
    assert shapes.spread([5, 5], [2, 2], 0, 100, 1) == pytest.approx([2.5, 5.5])
    assert shapes.spread([1, 50], [4, 4], 0, 100, 1) == pytest.approx([0, 48])
    assert shapes.spread([0, 0, 0], [4, 4, 4], 0, 14, 1) == pytest.approx([0, 5, 10])
    assert shapes.spread([99, 99], [4, 4], 0, 100, 1) == pytest.approx([91, 96])
    assert shapes.spread([5, 5], [4, 4], 0, 8, 1) is None


def test_boxes_and_lines_on_the_sheet():
    box = tc.upright
    assert tc.depth(box(0, 0, 10, 5), box(9, 4, 15, 8)) == pytest.approx(1)
    assert tc.depth(box(0, 0, 10, 5), box(10.1, 0, 12, 5)) == pytest.approx(-0.1)
    assert tc.depth(box(0, 0, 10, 5), box(2, 1, 4, 2)) == pytest.approx(1)  # one within the other: its height
    turned = ((5, 0), (10, 5), (5, 10), (0, 5))  # a square on its corner: its upright bounds would touch the other box
    assert tc.depth(turned, box(0, 0, 2, 2)) < 0 < tc.depth(turned, box(0, 0, 3, 3))
    assert tc.crossing(((0, 0), (10, 10)), ((0, 10), (10, 0))) == pytest.approx((5, 5))
    assert tc.crossing(((0, 0), (10, 10)), ((11, 0), (20, 0))) is None
    assert tc.crossing(((0, 0), (10, 0)), ((5, 0), (5, 5))) is None  # it ends on the other
    assert tc.crossing(((0, 0), (10, 0)), ((5, -0.0002), (5, 5))) is None  # or goes 0.2 mm (of 0.3) past it
    assert tc.crossing(((0, 0), (10, 0)), ((0, 1), (10, 1))) is None
    assert tc.inside(((-5, 1), (15, 1)), box(0, 0, 10, 2), 0) == pytest.approx(10)
    assert tc.inside(((-5, 1), (15, 1)), box(0, 0, 10, 2), 0.5) == pytest.approx(9)
    assert tc.inside(((-5, 0), (15, 0)), box(0, 0, 10, 2)) == 0  # along its lower edge
    assert tc.inside(((3, -5), (3, 1)), box(0, 0, 10, 2), 0) == pytest.approx(1)
    assert tc.inside(((20, 0), (30, 5)), box(0, 0, 10, 2)) == 0


def test_clashes_are_told_once_for_each_pair():
    text = lambda x, y: [tc.upright(x, y, x + 0.01, y + 0.003)]
    a = tc.Item("V", "A", text(0, 0), [((0.02, 0.02), (0.01, 0.0015))])
    b = tc.Item("V", "B", text(0.009, 0.002), [((0.03, 0.03), (0.019, 0.0035))])
    c = tc.Item("V", "C", text(0.03, 0), [((0.0, 0.02), (0.03, 0.0015))])  # from the left of A's feature to the right
    d = tc.Item("", "D", text(0.05, 0), thin=[((0.0, 0.001), (0.05, 0.001))])
    assert [(k, w) for k, _, w, _ in tc.clashes([a, b])] == [("text_overlap", "A and B lie on each other by 1.0 mm")]
    kind, view, what, at = tc.clashes([a, c])[0]
    assert (kind, view, what) == ("leader_crossing", "V", "the leaders or dimension lines of A and C cross")
    assert at[1] == pytest.approx(0.02 - 0.0185 / 0.03 * at[0])  # on the leader of C
    assert [(k, w) for k, _, w, _ in tc.clashes([a, d])] == [("line_through_text", "a line of D runs through A")]
    assert tc.clashes([c, d])[0][0] == "line_through_text" and tc.clashes([a]) == []
    edge = {"V": [((0.005, -0.01), (0.005, 0.01))]}
    assert tc.clashes([a, c], edge)[-1][:3] == ("line_through_text", "V", "an edge of the part runs through A")


def test_box_of_a_text():
    turned = tc.text_box("25", (10, 20), 3, math.pi / 2, 1, 6)  # reads upwards, held at its lower left corner
    assert tc.bounds(turned) == pytest.approx((7, 20, 10, 26))
    assert tc.bounds(tc.text_box("25", (10, 20), 3, 0, 1, 6)) == pytest.approx((10, 20, 16, 23))
    assert tc.bounds(tc.text_box("25", (10, 20), 3, 0, 2, 6)) == pytest.approx((7, 18.5, 13, 21.5))  # by its middle
    assert tc.bounds(tc.text_box("25", (10, 20), 3, 0, 3, 6)) == pytest.approx((4, 17, 10, 20))  # by its upper right corner


def test_dimension_line_and_extension_line():
    assert tc.on_arrow(((0, 0), (0.05, 0)), (0.05, 0), (1, 0))
    assert tc.on_arrow(((0, 0), (0.05, 0)), (0, 0), (-1, 0))
    assert not tc.on_arrow(((0.05, -0.01), (0.05, 0.002)), (0.05, 0), (1, 0))  # the arrow only ends at this one
    assert not tc.on_arrow(((0, 0.001), (0.05, 0.001)), (0.05, 0), (1, 0))
    assert not tc.on_arrow(((0, 0), (0, 0)), (0, 0), (1, 0))


def test_empty_fields_of_a_title_block():
    assert tc.empty_fields("", '$PRPSHEET:"Description"') == ["Description"]
    assert tc.empty_fields("BRACKET", '$PRPSHEET:"Description"') == []
    assert tc.empty_fields("REV", 'REV $PRPSHEET:"Revision"') == ["Revision"]
    assert tc.empty_fields("SCALE 1:2", 'SCALE $PRP:"SW-Sheet Scale"') == []
    assert tc.empty_fields("DRAWN", "DRAWN") == [] == tc.empty_fields("", "")
    assert tc.empty_fields("1 /", '$PRP:"SW-Current Sheet" / $PRP:"Total"') == []  # one of them has a value


def test_scale_in_words():
    assert tc.scale_shown(2, ["DETAIL B\nSCALE 2 : 1"]) and tc.scale_shown(0.4, ["1:2.5"]) and tc.scale_shown(0.4, ["1 : 2,5"])
    assert not tc.scale_shown(2, ["SECTION A-A", "SCALE 1:2", "RATIO 3:0"])


def test_notes_need_a_text_or_a_flag():
    for given in ({}, {"text": " "}, {"text": "DEBURR", "flag": 3}):
        with pytest.raises(SwError, match="Give text, or flag"):
            td.add_note(**given)
    for given in ({"attach": "edge@0,0,0"}, {"view": "Drawing View1"}):
        with pytest.raises(SwError, match="view and attach go together"):
            td.add_note("DEBURR", **given)


def test_sizes_of_welds():
    assert td._weld_side(True, "fillet", "z5", "3x50(100)") == ("z5", "FILL", "3x50(100)")
    assert td._weld_side(True, "fillet", " a4 ", "") == ("a4", "FILL", "") and td._weld_side(True, "fillet", "s8a6", "")[0] == "s8a6"
    assert td._weld_side(False, "fillet", "1/4", "2-4") == ("1/4", "FILL", "2-4") and td._weld_side(False, "v", "", "")[1] == "GV"
    with pytest.raises(SwError, match="'z5' for the leg or 'a5' for the throat"):
        td._weld_side(True, "fillet", "5", "")
    with pytest.raises(SwError, match="needs its size"):
        td._weld_side(False, "fillet", "", "")
    with pytest.raises(SwError, match="no flare_v weld in the ISO symbols"):
        td._weld_side(True, "flare_v", "", "")
    with pytest.raises(SwError, match="weld must be one of fillet"):
        td._weld_side(True, "filet", "z5", "")


def test_size_of_a_hole_callout():
    """A tolerance goes on the first diameter, or on the one size that is named."""
    from solidworks_mcp.callout import choose

    bore = ["thru hole diameter", "counterbore diameter", "counterbore depth"]
    assert choose(bore, None) == 0 and choose(bore, "Counterbore_Depth") == 2 and choose(bore, "depth") == 2
    for names, wanted in ((bore, "diameter"), (bore, "countersink"), (["thread depth"], None)):
        with pytest.raises(SwError, match="It has: "):
            choose(names, wanted)


def test_crop_outline():
    """A crop is a circle or a closed outline in sheet mm; false shows the view whole."""
    from solidworks_mcp.tools_drawing import _crop_outline

    assert _crop_outline(False) is None and _crop_outline([100, 50, 20]) == (0.1, 0.05, 0.02)
    square = [[0, 0], [10, 0], [10, 10], [0, 10]]
    assert _crop_outline(square) == _crop_outline(square + [[0, 0]]) == [(0, 0), (0.01, 0), (0.01, 0.01), (0, 0.01)]
    for wrong in (True, [1, 2], [1, 2, 0], [[0, 0], [1, 1]], [[0, 0], [10, 10], [10, 0], [0, 10]], [[0, 0], [0, 0], [1, 1]]):
        with pytest.raises(SwError):
            _crop_outline(wrong)
