"""Planner unit tests: correctness of the layered packing objectives."""
from app.planner import Firing, Piece, build_plan


def p(id, slots, weight, curve, glaze, due, seq=None):
    return Piece(
        id=id,
        seq=seq or id,
        name=f"P{id}",
        kiln_slots=slots,
        weight_g=weight,
        curve=curve,
        glaze_group=glaze,
        due_date=due,
    )


def f(id, unload, lo_slots, lo_load, up_slots, up_load, seq=None):
    return Firing(
        id=id,
        seq=seq or id,
        unload_date=unload,
        lower_slots=lo_slots,
        lower_load_g=lo_load,
        upper_slots=up_slots,
        upper_load_g=up_load,
    )


def scheduled_ids(plan):
    return {s["piece_id"] for s in plan["scheduled"]}


def test_everything_fits_in_one_firing():
    pieces = [
        p(1, 1, 100, "C1", "G1", "2026-12-10"),
        p(2, 1, 100, "C1", "G1", "2026-12-10"),
        p(3, 1, 100, "C1", "G1", "2026-12-10"),
    ]
    firings = [f(1, "2026-12-01", 2, 1000, 2, 1000)]
    plan = build_plan(pieces, firings)
    assert plan["summary"]["pieces_scheduled"] == 3
    assert plan["summary"]["firings_used"] == 1
    assert scheduled_ids(plan) == {1, 2, 3}
    # At most two pieces per layer, and no piece on both layers.
    for fr in plan["firings"]:
        for layer in ("lower", "upper"):
            assert len(fr[layer]["pieces"]) <= 2


def test_mixed_curve_needs_two_firings():
    pieces = [
        p(1, 1, 100, "C1", "G1", "2026-12-10"),
        p(2, 1, 100, "C2", "G1", "2026-12-10"),
    ]
    firings = [
        f(1, "2026-12-01", 2, 1000, 2, 1000),
        f(2, "2026-12-02", 2, 1000, 2, 1000),
    ]
    plan = build_plan(pieces, firings)
    assert scheduled_ids(plan) == {1, 2}
    assert plan["summary"]["firings_used"] == 2
    curves = [fr["curve"] for fr in plan["firings"]]
    assert sorted(curves) == ["C1", "C2"]


def test_mixed_glaze_needs_two_firings():
    pieces = [
        p(1, 1, 100, "C1", "G1", "2026-12-10"),
        p(2, 1, 100, "C1", "G2", "2026-12-10"),
    ]
    firings = [
        f(1, "2026-12-01", 2, 1000, 2, 1000),
        f(2, "2026-12-02", 2, 1000, 2, 1000),
    ]
    plan = build_plan(pieces, firings)
    assert scheduled_ids(plan) == {1, 2}
    assert plan["summary"]["firings_used"] == 2


def test_due_date_excludes_late_firing():
    pieces = [p(1, 1, 100, "C1", "G1", "2026-11-20")]
    firings = [f(1, "2026-12-01", 2, 1000, 2, 1000)]
    plan = build_plan(pieces, firings)
    assert plan["summary"]["pieces_scheduled"] == 0
    assert plan["unscheduled"][0]["piece_id"] == 1
    assert "出炉日期" in plan["unscheduled"][0]["reason"]


def test_unload_on_due_date_is_allowed():
    pieces = [p(1, 1, 100, "C1", "G1", "2026-12-01")]
    firings = [f(1, "2026-12-01", 2, 1000, 2, 1000)]
    plan = build_plan(pieces, firings)
    assert scheduled_ids(plan) == {1}


def test_weight_limit_enforced_by_layer():
    pieces = [
        p(1, 1, 700, "C1", "G1", "2026-12-10"),
        p(2, 1, 700, "C1", "G1", "2026-12-10"),
    ]
    firings = [f(1, "2026-12-01", 4, 1000, 4, 1000)]
    plan = build_plan(pieces, firings)
    # 1400 g total > 1000 on one layer, but 700 each fits one per layer.
    assert scheduled_ids(plan) == {1, 2}
    assert plan["summary"]["firings_used"] == 1


def test_slot_limit_enforced():
    pieces = [p(i, 1, 50, "C1", "G1", "2026-12-10") for i in range(1, 7)]
    firings = [f(1, "2026-12-01", 2, 10000, 2, 10000)]
    plan = build_plan(pieces, firings)
    assert plan["summary"]["pieces_scheduled"] == 4
    assert plan["summary"]["pieces_unscheduled"] == 2
    assert len(plan["unscheduled"]) == 2


def test_oversized_piece_reports_reason():
    pieces = [p(1, 9, 100, "C1", "G1", "2026-12-10")]
    firings = [f(1, "2026-12-01", 2, 1000, 2, 1000)]
    plan = build_plan(pieces, firings)
    assert plan["summary"]["pieces_scheduled"] == 0
    assert "单件超出" in plan["unscheduled"][0]["reason"]


def test_prefers_more_pieces_over_fewer_firings():
    # One tight firing could hold both cheap pieces, while using both firings
    # fits a third piece too -> maximizing count must win.
    pieces = [
        p(1, 1, 100, "C1", "G1", "2026-12-10"),
        p(2, 1, 100, "C1", "G1", "2026-12-10"),
        p(3, 1, 100, "C1", "G1", "2026-12-10"),
    ]
    firings = [
        f(1, "2026-12-01", 2, 1000, 0, 0),
        f(2, "2026-12-03", 1, 1000, 0, 0),
    ]
    plan = build_plan(pieces, firings)
    assert plan["summary"]["pieces_scheduled"] == 3
    assert plan["summary"]["firings_used"] == 2


def test_minimises_firings_at_same_piece_count():
    pieces = [
        p(1, 1, 100, "C1", "G1", "2026-12-10"),
        p(2, 1, 100, "C1", "G1", "2026-12-10"),
    ]
    firings = [
        f(1, "2026-12-01", 2, 1000, 2, 1000),
        f(2, "2026-12-02", 2, 1000, 2, 1000),
        f(3, "2026-12-03", 2, 1000, 2, 1000),
    ]
    plan = build_plan(pieces, firings)
    assert plan["summary"]["pieces_scheduled"] == 2
    assert plan["summary"]["firings_used"] == 1


def test_each_piece_appears_once():
    pieces = [
        p(i, 1, 50, "C1", "G1", "2026-12-10") for i in range(1, 9)
    ]
    firings = [
        f(1, "2026-12-01", 2, 10000, 2, 10000),
        f(2, "2026-12-02", 2, 10000, 2, 10000),
        f(3, "2026-12-03", 2, 10000, 2, 10000),
    ]
    plan = build_plan(pieces, firings)
    seen = [s["piece_id"] for s in plan["scheduled"]]
    assert len(seen) == len(set(seen))
    assert plan["summary"]["pieces_scheduled"] == 8
    assert plan["summary"]["firings_used"] == 2  # 4 per firing on two layers


def test_empty_inputs():
    plan = build_plan([], [])
    assert plan["scheduled"] == []
    assert plan["summary"]["pieces_scheduled"] == 0
