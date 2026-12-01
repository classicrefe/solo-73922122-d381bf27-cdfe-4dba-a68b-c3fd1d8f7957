"""保温时段判定引擎（纯函数，无 I/O）。

输入约定（由 API 层负责校验，引擎内再做防御性整理）：

* 时刻都是「开烧后的整秒」非负整数，温度是整数；
* 测温记录 ``readings`` 为 ``(t_sec, temp)`` 序列，时刻唯一；
* 停电区间 ``outages`` 为 ``(start, end)`` 序列，**含起点、不含终点**；
* 保温工艺要求给出温度闭区间 ``[temp_min, temp_max]`` 与最短保温秒数。

判定规则：

* 相邻两次测温相隔 **至多 60 秒** 时，对之间的每个整秒做线性插值；
  相隔超过 60 秒的部分算缺测，不计入任何合格段；
* 温度比较使用整数交叉相乘，避免浮点误差；闭区间边界算达标；
* 停电区间（含起点、不含终点）覆盖的整秒一律不合格；
* 合格连续段按精确时刻 ``[start, end)`` 返回，并要求持续秒数
  ``end - start`` 不短于最短保温秒数。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Sequence

#: 相邻测温间隔的插值上限（秒）：恰好 60 秒可插值，61 秒起算缺测。
MAX_GAP_SECONDS = 60


@dataclass(frozen=True)
class Reading:
    t_sec: int
    temp_c: int


# --------------------------------------------------------------------------
# 整数区间工具：区间一律为含起点、不含终点的 [start, end)
# --------------------------------------------------------------------------
def _merge_ranges(ranges: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    ordered = sorted((s, e) for s, e in ranges if e > s)
    merged: list[list[int]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged]


def _subtract_outages(
    ranges: Sequence[tuple[int, int]], outages: Sequence[tuple[int, int]]
) -> list[tuple[int, int]]:
    """从温度合格区间里扣掉停电区间（双方都是含起点、不含终点）。"""
    result: list[tuple[int, int]] = list(ranges)
    for outage_start, outage_end in sorted(outages):
        if outage_end <= outage_start:
            continue
        remaining: list[tuple[int, int]] = []
        for start, end in result:
            if outage_end <= start or outage_start >= end:
                remaining.append((start, end))  # 完全不相交
                continue
            if outage_start > start:
                remaining.append((start, outage_start))
            if outage_end < end:
                remaining.append((outage_end, end))
        result = remaining
    return result


def _in_range_ranges_between(
    first: Reading, second: Reading, temp_min: int, temp_max: int
) -> list[tuple[int, int]]:
    """两次相邻测温之间温度落在闭区间内的整秒区间（含两个端点）。

    线性温度 ``T(t) = Ta + (Tb - Ta) * (t - Ta) / d``，用交叉相乘
    ``temp_min * d <= Ta*d + (Tb-Ta)*(t-Ta) <= temp_max * d`` 做整数比较，
    全程不引入浮点。
    """
    gap = second.t_sec - first.t_sec
    if gap <= 0 or gap > MAX_GAP_SECONDS:
        return []
    good: list[tuple[int, int]] = []
    run_start: int | None = None
    for t in range(first.t_sec, second.t_sec + 1):
        scaled = first.temp_c * gap + (second.temp_c - first.temp_c) * (
            t - first.t_sec
        )
        if temp_min * gap <= scaled <= temp_max * gap:
            if run_start is None:
                run_start = t
        elif run_start is not None:
            good.append((run_start, t))  # [run_start, t)
            run_start = None
    if run_start is not None:
        good.append((run_start, second.t_sec + 1))
    return good


# --------------------------------------------------------------------------
# 主入口
# --------------------------------------------------------------------------
def find_holding_segments(
    readings: Sequence[tuple[int, int] | Reading],
    outages: Sequence[tuple[int, int]],
    temp_min: int,
    temp_max: int,
    min_hold_seconds: int,
) -> list[dict[str, int]]:
    """列出全部达标保温连续段，按开始时刻升序。

    返回 ``[{"start_sec", "end_sec", "duration_sec"}, ...]``，区间含起点、
    不含终点；段长（整秒数）为 ``end_sec - start_sec``。
    """
    def as_reading(r: Any) -> Reading:
        if isinstance(r, Reading):
            return r
        if isinstance(r, dict):
            return Reading(int(r["t_sec"]), int(r["temp_c"]))
        return Reading(int(r[0]), int(r[1]))

    points = sorted((as_reading(r) for r in readings), key=lambda r: r.t_sec)
    if len({r.t_sec for r in points}) != len(points):
        raise ValueError("测温记录时刻重复")
    if any(r.t_sec < 0 for r in points):
        raise ValueError("测温时刻不能为负")

    ranges: list[tuple[int, int]] = []
    # 单个测温点本身是已知值：温度达标时该一秒合格。
    for reading in points:
        if temp_min <= reading.temp_c <= temp_max:
            ranges.append((reading.t_sec, reading.t_sec + 1))
    # 相邻间隔不超过 60 秒时补全插值整秒；更大的间隔留作缺测。
    for first, second in zip(points, points[1:]):
        ranges.extend(
            _in_range_ranges_between(first, second, temp_min, temp_max)
        )

    ranges = _merge_ranges(ranges)
    ranges = _subtract_outages(ranges, outages)
    return [
        {
            "start_sec": start,
            "end_sec": end,
            "duration_sec": end - start,
        }
        for start, end in ranges
        if end - start >= min_hold_seconds
    ]


def segment_qualifies(
    start_sec: int,
    end_sec: int,
    readings: Sequence[tuple[int, int] | Reading],
    outages: Sequence[tuple[int, int]],
    temp_min: int,
    temp_max: int,
    min_hold_seconds: int,
) -> bool:
    """签字前复核：``[start_sec, end_sec)`` 是否整体落在某个达标段内。

    与列表展示共用同一套计算，保证「看到的」和「能签的」完全一致，
    且提交时按最新资料重新计算，防止选段后资料被改仍签字成功。
    """
    if end_sec <= start_sec or start_sec < 0:
        return False
    if end_sec - start_sec < min_hold_seconds:
        return False
    for segment in find_holding_segments(
        readings, outages, temp_min, temp_max, min_hold_seconds
    ):
        if segment["start_sec"] <= start_sec and end_sec <= segment["end_sec"]:
            return True
    return False
