"""Layered kiln scheduling.

Rules encoded here:
* a piece is placed on exactly one layer of at most one firing;
* a firing may only contain pieces whose unloading date <= due date;
* a firing uses a single firing curve and a single glaze group;
* each layer has independent slot-count and load (weight) limits;
* objectives: maximise scheduled pieces, then minimise used firings.
"""
from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from typing import Any


@dataclass(frozen=True)
class Piece:
    id: int
    seq: int
    name: str
    kiln_slots: int
    weight_g: int
    curve: str
    glaze_group: str
    due_date: str


@dataclass(frozen=True)
class Firing:
    id: int
    seq: int
    unload_date: str
    lower_slots: int
    lower_load_g: int
    upper_slots: int
    upper_load_g: int


@dataclass(frozen=True)
class Placement:
    piece: Piece
    layer: str  # "lower" | "upper"


@dataclass(frozen=True)
class FiringConfig:
    firing: Firing
    curve: str
    glaze_group: str
    mask: int
    placements: tuple[Placement, ...]


_LAYER_CODES = (0, 1, 2)  # 0 = unused, 1 = lower, 2 = upper


def _configs_for_firing(
    firing: Firing, eligible: list[Piece], bit_of: dict[int, int]
) -> list[FiringConfig]:
    """All homogeneous, capacity-feasible (mask, layer split) options.

    ``eligible`` is ordered deterministically.  At most 3^8 = 6561 splits are
    inspected per firing, so exhaustive enumeration is cheap and exact.
    Masks use the global piece bit positions so they compose across firings.
    """
    configs: dict[int, FiringConfig] = {}
    for codes in product(_LAYER_CODES, repeat=len(eligible)):
        lower: list[Piece] = []
        upper: list[Piece] = []
        mask = 0
        for code, piece in zip(codes, eligible):
            if code == 0:
                continue
            mask |= 1 << bit_of[piece.id]
            (lower if code == 1 else upper).append(piece)
        if mask == 0 or mask in configs:
            continue
        if sum(p.kiln_slots for p in lower) > firing.lower_slots:
            continue
        if sum(p.weight_g for p in lower) > firing.lower_load_g:
            continue
        if sum(p.kiln_slots for p in upper) > firing.upper_slots:
            continue
        if sum(p.weight_g for p in upper) > firing.upper_load_g:
            continue
        selected = lower + upper
        curves = {p.curve for p in selected}
        glazes = {p.glaze_group for p in selected}
        if len(curves) != 1 or len(glazes) != 1:
            continue
        configs[mask] = FiringConfig(
            firing=firing,
            curve=next(iter(curves)),
            glaze_group=next(iter(glazes)),
            mask=mask,
            placements=tuple(
                [Placement(p, "lower") for p in lower]
                + [Placement(p, "upper") for p in upper]
            ),
        )
    return sorted(configs.values(), key=lambda c: c.mask)


def build_plan(pieces: list[Piece], firings: list[Firing]) -> dict[str, Any]:
    pieces = sorted(pieces, key=lambda p: (p.due_date, p.seq, p.id))
    firings = sorted(firings, key=lambda f: (f.seq, f.id))
    bit_of = {piece.id: index for index, piece in enumerate(pieces)}

    configs: list[list[FiringConfig]] = []
    for firing in firings:
        eligible = [p for p in pieces if firing.unload_date <= p.due_date]
        configs.append(_configs_for_firing(firing, eligible, bit_of))

    # DP across firings.  State key: bitmask of already-scheduled pieces.
    # Value: the fewest firings that reach that mask.
    used_count: dict[int, int] = {0: 0}
    # Per firing: mask -> (previous mask, chosen config index, firing count).
    history: list[dict[int, tuple[int, int, int]]] = []
    for firing_index, options in enumerate(configs):
        layer: dict[int, tuple[int, int, int]] = {}
        next_used: dict[int, int] = {}
        # Skipping a firing carries every previous state over at no cost.
        for mask, count in used_count.items():
            next_used[mask] = count
            layer[mask] = (mask, -1, count)
        for mask, count in used_count.items():
            for config_index, config in enumerate(options):
                if mask & config.mask:
                    continue
                new_mask = mask | config.mask
                new_count = count + 1
                current = next_used.get(new_mask)
                if current is None or new_count < current:
                    next_used[new_mask] = new_count
                    layer[new_mask] = (mask, config_index, new_count)
        used_count = next_used
        history.append(layer)

    def popcount(n: int) -> int:
        return bin(n).count("1")

    best_mask = 0
    best_score = (0, 0)  # (pieces scheduled, -firings used)
    for mask, count in used_count.items():
        score = (popcount(mask), -count)
        if score > best_score:
            best_score = score
            best_mask = mask

    chosen: list[FiringConfig] = []
    cursor = best_mask
    for firing_index in range(len(configs) - 1, -1, -1):
        entry = history[firing_index].get(cursor)
        if entry is None:
            break
        prev_mask, config_index, _count = entry
        if config_index >= 0:
            chosen.append(configs[firing_index][config_index])
            cursor = prev_mask
    chosen.reverse()

    reasons = _unscheduled_reasons(pieces, firings, best_mask, bit_of)

    scheduled: list[dict[str, Any]] = []
    firing_summary: list[dict[str, Any]] = []
    for config in chosen:
        firing = config.firing
        lower = [p for p in config.placements if p.layer == "lower"]
        upper = [p for p in config.placements if p.layer == "upper"]
        for p in config.placements:
            piece = p.piece
            scheduled.append(
                {
                    "piece_id": piece.id,
                    "piece_name": piece.name,
                    "firing_id": firing.id,
                    "firing_seq": firing.seq,
                    "unload_date": firing.unload_date,
                    "layer": p.layer,
                    "kiln_slots": piece.kiln_slots,
                    "weight_g": piece.weight_g,
                    "curve": piece.curve,
                    "glaze_group": piece.glaze_group,
                    "due_date": piece.due_date,
                }
            )
        firing_summary.append(
            {
                "firing_id": firing.id,
                "firing_seq": firing.seq,
                "unload_date": firing.unload_date,
                "curve": config.curve,
                "glaze_group": config.glaze_group,
                "lower": {
                    "slots_cap": firing.lower_slots,
                    "slots_used": sum(p.piece.kiln_slots for p in lower),
                    "load_cap": firing.lower_load_g,
                    "load_used": sum(p.piece.weight_g for p in lower),
                    "pieces": [_piece_view(p.piece, "lower", firing) for p in lower],
                },
                "upper": {
                    "slots_cap": firing.upper_slots,
                    "slots_used": sum(p.piece.kiln_slots for p in upper),
                    "load_cap": firing.upper_load_g,
                    "load_used": sum(p.piece.weight_g for p in upper),
                    "pieces": [_piece_view(p.piece, "upper", firing) for p in upper],
                },
            }
        )

    unscheduled = [
        {
            "piece_id": p.id,
            "piece_name": p.name,
            "kiln_slots": p.kiln_slots,
            "weight_g": p.weight_g,
            "curve": p.curve,
            "glaze_group": p.glaze_group,
            "due_date": p.due_date,
            "reason": reasons.get(p.id, ""),
        }
        for p in pieces
        if not best_mask & (1 << bit_of[p.id])
    ]
    scheduled.sort(key=lambda s: (s["firing_seq"], s["layer"], s["piece_id"]))

    return {
        "scheduled": scheduled,
        "firings": firing_summary,
        "unscheduled": unscheduled,
        "summary": {
            "pieces_total": len(pieces),
            "pieces_scheduled": popcount(best_mask),
            "pieces_unscheduled": len(pieces) - popcount(best_mask),
            "firings_available": len(firings),
            "firings_used": len(chosen),
        },
    }


def _piece_view(piece: Piece, layer: str, firing: Firing) -> dict[str, Any]:
    return {
        "piece_id": piece.id,
        "piece_name": piece.name,
        "kiln_slots": piece.kiln_slots,
        "weight_g": piece.weight_g,
        "curve": piece.curve,
        "glaze_group": piece.glaze_group,
        "layer": layer,
        "firing_id": firing.id,
    }


def _unscheduled_reasons(
    pieces: list[Piece], firings: list[Firing], mask: int, bit_of: dict[int, int]
) -> dict[int, str]:
    """Explain, in decreasing order of certainty, why a piece is left out."""
    reasons: dict[int, str] = {}
    for piece in pieces:
        if mask & (1 << bit_of[piece.id]):
            continue
        eligible = [f for f in firings if f.unload_date <= piece.due_date]
        if not eligible:
            reasons[piece.id] = "交期早于所有可用炉次的出炉日期"
            continue
        fits_somewhere = any(
            (piece.kiln_slots <= f.lower_slots and piece.weight_g <= f.lower_load_g)
            or (piece.kiln_slots <= f.upper_slots and piece.weight_g <= f.upper_load_g)
            for f in eligible
        )
        if not fits_somewhere:
            reasons[piece.id] = "单件超出所有可用炉次任一层的窑位或载重上限"
            continue
        reasons[piece.id] = "窑位/载重已满，或可用炉次已被其他曲线与釉料组占用"
    return reasons
