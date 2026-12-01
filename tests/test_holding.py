"""保温判定引擎单元测试：插值、缺测、停电、闭区间与复签复核。"""
import pytest

from app.holding import (
    MAX_GAP_SECONDS,
    find_holding_segments,
    segment_qualifies,
)


def test_basic_in_range_run_with_interpolation():
    # 1000s、1060s 均在 [1200,1250] 之外，但中间 1020s..1040s 落入区间。
    readings = [(1000, 1100), (1060, 1300)]
    segments = find_holding_segments(readings, [], 1200, 1250, 1)
    # T(t) = 1100 + (200/60)*(t-1000)；1200 <= T <= 1250 对应 1030..1045 秒。
    assert segments == [
        {"start_sec": 1030, "end_sec": 1046, "duration_sec": 16}
    ]


def test_gap_over_60_seconds_is_missing():
    # 相隔 61 秒：不插值，两个端点各自只占一秒且都达标，但连不成 3 秒段。
    readings = [(0, 1200), (61, 1200)]
    assert find_holding_segments(readings, [], 1100, 1300, 3) == []
    # 短段仍能按单秒列出。
    one_sec = find_holding_segments(readings, [], 1100, 1300, 1)
    assert one_sec == [
        {"start_sec": 0, "end_sec": 1, "duration_sec": 1},
        {"start_sec": 61, "end_sec": 62, "duration_sec": 1},
    ]


def test_gap_exactly_60_seconds_interpolates():
    readings = [(0, 1200), (60, 1200)]
    segments = find_holding_segments(readings, [], 1100, 1300, 61)
    assert segments == [
        {"start_sec": 0, "end_sec": 61, "duration_sec": 61}
    ]
    assert MAX_GAP_SECONDS == 60


def test_outage_splits_segment_half_open():
    readings = [(t, 1200) for t in range(0, 101, 10)]
    # 停电 [40, 50)：含 40 不含 50，整段被切成两段。
    segments = find_holding_segments(readings, [(40, 50)], 1100, 1300, 1)
    assert segments == [
        {"start_sec": 0, "end_sec": 40, "duration_sec": 40},
        {"start_sec": 50, "end_sec": 101, "duration_sec": 51},
    ]


def test_outage_touching_endpoints_does_not_eat_neighbour_second():
    readings = [(t, 1200) for t in range(0, 31, 10)]
    # 停电 [10, 20)，相邻停电 [20, 25) 首尾相接允许。
    segments = find_holding_segments(
        readings, [(10, 20), (20, 25)], 1100, 1300, 1
    )
    assert segments == [
        {"start_sec": 0, "end_sec": 10, "duration_sec": 10},
        {"start_sec": 25, "end_sec": 31, "duration_sec": 6},
    ]


def test_min_hold_filters_short_segments():
    readings = [(0, 1200), (10, 1200), (20, 1400), (30, 1200), (40, 1200)]
    segments = find_holding_segments(readings, [], 1100, 1300, 11)
    # 前段 0..? 长度 11 秒（0..10，端点 10 达标，11..20 温度超标）；
    # 后段不足 11 秒被滤掉。
    assert all(s["duration_sec"] >= 11 for s in segments)
    assert segments[0]["start_sec"] == 0


def test_closed_bounds_are_inclusive():
    # 从 1199 线性升到 1201，温度恰为 1200 的整秒必须算达标。
    readings = [(0, 1199), (2, 1201)]
    segments = find_holding_segments(readings, [], 1200, 1200, 1)
    # t=1 时 T=1200 恰在闭区间内。
    assert segments == [
        {"start_sec": 1, "end_sec": 2, "duration_sec": 1}
    ]


def test_integer_interpolation_avoids_float_drift():
    # 除不尽的斜率：200/60，边界整秒仍由交叉相乘精确判定。
    readings = [(0, 0), (60, 200)]
    segments = find_holding_segments(readings, [], 100, 100, 1)
    # T(t)=200t/60，T(30)=100 恰好达标。
    assert segments == [
        {"start_sec": 30, "end_sec": 31, "duration_sec": 1}
    ]


def test_unsorted_and_duplicate_inputs():
    readings = [(20, 1200), (0, 1200), (10, 1200)]
    segments = find_holding_segments(readings, [], 1100, 1300, 5)
    assert segments == [
        {"start_sec": 0, "end_sec": 21, "duration_sec": 21}
    ]
    with pytest.raises(ValueError):
        find_holding_segments([(5, 1200), (5, 1210)], [], 1100, 1300, 1)


def test_segment_qualifies_matches_listed_segments():
    readings = [(t, 1200) for t in range(0, 101, 10)]
    outages = [(40, 50)]
    args = (readings, outages, 1100, 1300, 20)
    assert segment_qualifies(5, 30, *args) is True   # 落在前段内部
    assert segment_qualifies(0, 40, *args) is True    # 整段等于前段
    assert segment_qualifies(50, 101, *args) is True
    assert segment_qualifies(0, 50, *args) is False   # 跨过停电
    assert segment_qualifies(0, 101, *args) is False
    assert segment_qualifies(0, 40, readings, outages, 1100, 1300, 41) is False
    assert segment_qualifies(10, 10, *args) is False  # 空区间
    assert segment_qualifies(-1, 5, *args) is False


def test_reevaluate_scenario_backfilled_outage():
    """模拟交班补记停电：原签段先合格，补记后转不合格。"""
    readings = [(t, 1200) for t in range(0, 121, 10)]
    args = (readings, [], 1100, 1300, 60)
    assert segment_qualifies(0, 90, *args) is True
    # 补记一段落在原签时段内部的停电。
    args_after = (readings, [(30, 45)], 1100, 1300, 60)
    assert segment_qualifies(0, 90, *args_after) is False
    # 停电之外仍有其他合格段，但原签时段不会自动恢复。
    assert find_holding_segments(*args_after), "应仍存在其他合格段"


def test_no_readings_or_single_reading():
    assert find_holding_segments([], [], 100, 200, 1) == []
    segments = find_holding_segments([(5, 150)], [], 100, 200, 1)
    assert segments == [
        {"start_sec": 5, "end_sec": 6, "duration_sec": 1}
    ]
    assert segment_qualifies(5, 6, [(5, 150)], [], 100, 200, 1) is True
