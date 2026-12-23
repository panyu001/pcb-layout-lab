# -*- coding: utf-8 -*-
"""布局评估指标。

在真正布线前，用 HPWL、MST 线长、飞线交叉、重叠与约束违反等代理指标
比较原始布局与算法提案的优劣。
"""

from __future__ import annotations

import math
import re
from typing import Any

from constraints import LayoutConstraints
from pcb_model import PcbBoard
from proposal import Proposal, target_state, transform_pad_position, validate_proposal

_POWER_NET_RE = re.compile(
    r"^(?:[ADPS]?GND|GND[A-Z0-9_]*|VSS|VCC[A-Z0-9_]*|VDD[A-Z0-9_]*|VEE|VBUS|VIN[A-Z0-9_]*|"
    r"VREF[+-]?|VM|VTH_[A-Z0-9_]+|VLED|AVDD|DVDD|IOVDD|"
    r"\+?\d+(?:\.\d+)?V\d*|\d+V\d*|3V3A?|5V|12V|24V|36V)$",
    re.I,
)


DEFAULT_WEIGHTS: dict[str, float] = {
    "hpwl": 1.0,
    "wirelength": 1.0,
    "crossing": 20.0,
    "overlap": 10.0,
    "issue": 50.0,
    "move_distance": 0.0,
}


def normalize_weights(weights: dict[str, Any] | None = None) -> dict[str, float]:
    """合并用户权重与默认权重，缺失或非法值回退到默认值。"""
    merged = dict(DEFAULT_WEIGHTS)
    if not weights:
        return merged
    for key, value in weights.items():
        if key in merged:
            try:
                merged[key] = float(value)
            except (TypeError, ValueError):
                pass
    return merged


def is_global_net(net: str, fanout: int = 0) -> bool:
    """电源/地等全局网络不参与布局线长与交叉统计。"""
    if not net:
        return True
    if _POWER_NET_RE.match(net.strip()):
        return True
    return fanout >= 9


def _mst_edges(points: list[tuple[float, float]]) -> list[tuple[int, int, float]]:
    """返回点集的最小生成树边 (i, j, length)。"""
    n = len(points)
    if n < 2:
        return []
    used = [False] * n
    dist = [math.inf] * n
    parent = [-1] * n
    dist[0] = 0.0
    edges: list[tuple[int, int, float]] = []
    for _ in range(n):
        u = -1
        best = math.inf
        for i in range(n):
            if not used[i] and dist[i] < best:
                best = dist[i]
                u = i
        if u < 0:
            break
        used[u] = True
        if parent[u] >= 0:
            edges.append((parent[u], u, dist[u]))
        ux, uy = points[u]
        for v in range(n):
            if used[v]:
                continue
            d = math.hypot(points[v][0] - ux, points[v][1] - uy)
            if d < dist[v]:
                dist[v] = d
                parent[v] = u
    return edges


def _segments_cross(
    a: tuple[float, float], b: tuple[float, float],
    c: tuple[float, float], d: tuple[float, float],
) -> bool:
    """判断两条线段是否严格相交（共享端点不算）。"""
    if a == c or a == d or b == c or b == d:
        return False

    def cross(o: tuple[float, float], p: tuple[float, float], q: tuple[float, float]) -> float:
        return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])

    d1 = cross(c, d, a)
    d2 = cross(c, d, b)
    d3 = cross(a, b, c)
    d4 = cross(a, b, d)
    eps = 1e-9
    return ((d1 > eps and d2 < -eps) or (d1 < -eps and d2 > eps)) and (
        (d3 > eps and d4 < -eps) or (d3 < -eps and d4 > eps)
    )


def compute_metrics(
    board: PcbBoard,
    proposal: Proposal | dict | None = None,
    constraints: LayoutConstraints | None = None,
    validation=None,
    weights: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """计算布局指标；proposal 为 None 时评估原始布局。"""
    weights = normalize_weights(weights)
    constraints = constraints or LayoutConstraints()
    prop = Proposal.from_dict(proposal) if proposal is not None else Proposal()
    validation = validation or validate_proposal(board, prop, constraints)
    target = target_state(board, prop)
    comp_by_des = {c.designator: c for c in board.components}

    # 每个网络的目标焊盘坐标
    net_points: dict[str, list[tuple[float, float]]] = {}
    for pad in board.pads:
        if not pad.net:
            continue
        comp = comp_by_des.get(pad.component)
        if comp is not None:
            tx, ty, trot = target[comp.designator]
            x, y = transform_pad_position(comp, pad.x, pad.y, tx, ty, trot)
        else:
            x, y = pad.x, pad.y
        net_points.setdefault(pad.net, []).append((x, y))

    hpwl_all = 0.0
    hpwl_signal = 0.0
    wirelength_signal = 0.0
    edges_by_net: dict[str, list[tuple[tuple[float, float], tuple[float, float]]]] = {}

    for net, pts in net_points.items():
        if len(pts) < 2:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        hpwl = (max(xs) - min(xs)) + (max(ys) - min(ys))
        hpwl_all += hpwl
        if is_global_net(net, len(pts)):
            continue
        hpwl_signal += hpwl
        edges = _mst_edges(pts)
        wirelength_signal += sum(e[2] for e in edges)
        edges_by_net[net] = [(pts[i], pts[j]) for i, j, _ in edges]

    # 飞线交叉数（仅信号网络）
    crossing = 0
    net_names = list(edges_by_net.keys())
    for i in range(len(net_names)):
        for j in range(i + 1, len(net_names)):
            if net_names[i] == net_names[j]:
                continue
            for a, b in edges_by_net[net_names[i]]:
                for c, d in edges_by_net[net_names[j]]:
                    if _segments_cross(a, b, c, d):
                        crossing += 1

    weighted_cost = (
        weights["hpwl"] * hpwl_signal
        + weights["wirelength"] * wirelength_signal
        + weights["crossing"] * crossing
        + weights["overlap"] * validation.overlap_area
        + weights["issue"] * len(validation.issues)
        + weights["move_distance"] * validation.moved_distance
    )

    return {
        "component_count": len(board.components),
        "net_count": len(net_points),
        "signal_net_count": len(edges_by_net),
        "hpwl_all_mm": round(hpwl_all, 3),
        "hpwl_signal_mm": round(hpwl_signal, 3),
        "wirelength_signal_mm": round(wirelength_signal, 3),
        "crossings_signal": crossing,
        "overlap_pairs": len(validation.overlap_pairs),
        "overlap_area_mm2": round(validation.overlap_area, 3),
        "moved_count": validation.moved_count,
        "moved_distance_mm": round(validation.moved_distance, 3),
        "constraint_violations": len(validation.issues),
        "weighted_cost": round(weighted_cost, 3),
        "weights": weights,
    }
