# -*- coding: utf-8 -*-
"""快速模拟走线（预览用，不写回嘉立创EDA）。

基于布局提案后的焊盘坐标，为每个信号网络的 MST 边生成 45° 折线走线，
估算顶层/底层分配、过孔数量、走线总长与网格拥塞热力图。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any

from constraints import LayoutConstraints
from metrics import is_global_net
from pcb_model import PcbBoard, layer_side
from proposal import Proposal, target_state, transform_pad_position


@dataclass
class SimulatedRoute:
    net: str
    points: list[tuple[float, float]]
    layer: int | str = 1
    width: float = 0.25


@dataclass
class SimulatedRouting:
    routes: list[SimulatedRoute] = field(default_factory=list)
    vias: list[tuple[float, float, str]] = field(default_factory=list)
    completion_rate: float = 1.0
    congestion: float = 0.0
    total_length_mm: float = 0.0
    via_count: int = 0
    signal_net_count: int = 0
    routed_nets: int = 0
    max_cell_count: int = 0
    mean_cell_count: float = 0.0
    cell_mm: float = 4.0
    grid: list[dict[str, Any]] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "completion_rate": round(self.completion_rate, 4),
            "congestion": round(self.congestion, 4),
            "total_length_mm": round(self.total_length_mm, 2),
            "via_count": self.via_count,
            "signal_net_count": self.signal_net_count,
            "routed_nets": self.routed_nets,
            "route_count": len(self.routes),
            "max_cell_count": self.max_cell_count,
            "mean_cell_count": round(self.mean_cell_count, 2),
            "cell_mm": self.cell_mm,
        }


def _mst_edges(points: list[tuple[float, float]]) -> list[tuple[int, int]]:
    n = len(points)
    if n < 2:
        return []
    used = [False] * n
    dist = [math.inf] * n
    parent = [-1] * n
    dist[0] = 0.0
    edges: list[tuple[int, int]] = []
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
            edges.append((parent[u], u))
        ux, uy = points[u]
        for v in range(n):
            if used[v]:
                continue
            d = math.hypot(points[v][0] - ux, points[v][1] - uy)
            if d < dist[v]:
                dist[v] = d
                parent[v] = u
    return edges


def _route_points(a: tuple[float, float], b: tuple[float, float]) -> list[tuple[float, float]]:
    """生成 45° 折线路径（先斜线后直线）。"""
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    adx, ady = abs(dx), abs(dy)
    if adx < 1e-6 or ady < 1e-6:
        return [a, b]
    d = min(adx, ady)
    mx = ax + (d if dx >= 0 else -d)
    my = ay + (d if dy >= 0 else -d)
    return [a, (mx, my), b]


def simulate_routing(
    board: PcbBoard,
    proposal: Proposal | dict | None = None,
    constraints: LayoutConstraints | None = None,
    cell_mm: float = 4.0,
    route_width: float = 0.25,
) -> SimulatedRouting:
    """根据当前布局/提案生成模拟走线、过孔与拥塞网格。"""
    prop = Proposal.from_dict(proposal) if proposal is not None else Proposal()
    target = target_state(board, prop)
    comp_by_des = {c.designator: c for c in board.components}

    # 收集每个网络的焊盘（变换到提案目标位置）
    net_pads: dict[str, list[tuple[float, float, int | str]]] = {}
    for pad in board.pads:
        if not pad.net:
            continue
        comp = comp_by_des.get(pad.component)
        if comp is not None:
            tx, ty, trot = target[comp.designator]
            x, y = transform_pad_position(comp, pad.x, pad.y, tx, ty, trot)
        else:
            x, y = pad.x, pad.y
        net_pads.setdefault(pad.net, []).append((x, y, pad.layer))

    x0, y0, x1, y1 = board.bounds()
    cell = max(0.5, float(cell_mm or 4.0))
    nx = max(1, int(math.ceil(max(1e-6, x1 - x0) / cell)))
    ny = max(1, int(math.ceil(max(1e-6, y1 - y0) / cell)))
    counts: dict[tuple[int, int], int] = {}

    routes: list[SimulatedRoute] = []
    vias: list[tuple[float, float, str]] = []
    total_length = 0.0
    routed_nets = 0
    signal_nets = 0

    for net, pads in net_pads.items():
        if len(pads) < 2 or is_global_net(net, len(pads)):
            continue
        signal_nets += 1
        points = [(p[0], p[1]) for p in pads]
        edges = _mst_edges(points)
        if not edges:
            continue
        routed_nets += 1
        for i, j in edges:
            a = points[i]
            b = points[j]
            side_a = layer_side(pads[i][2])
            side_b = layer_side(pads[j][2])
            if side_a == "bottom" and side_b == "bottom":
                route_layer: int | str = 2
            else:
                route_layer = 1
            if side_a == "bottom" and side_b != "bottom":
                vias.append((round(a[0], 3), round(a[1], 3), net))
            if side_b == "bottom" and side_a != "bottom":
                vias.append((round(b[0], 3), round(b[1], 3), net))
            pts = _route_points(a, b)
            routes.append(SimulatedRoute(net=net, points=pts, layer=route_layer, width=route_width))
            for p, q in zip(pts, pts[1:]):
                seg_len = math.hypot(q[0] - p[0], q[1] - p[1])
                total_length += seg_len
                steps = max(1, int(seg_len / 0.5))
                for k in range(steps + 1):
                    t = k / steps
                    x = p[0] + (q[0] - p[0]) * t
                    y = p[1] + (q[1] - p[1]) * t
                    ix = max(0, min(nx - 1, int((x - x0) / cell)))
                    iy = max(0, min(ny - 1, int((y - y0) / cell)))
                    counts[(ix, iy)] = counts.get((ix, iy), 0) + 1

    max_count = max(counts.values()) if counts else 0
    mean_count = (sum(counts.values()) / (nx * ny)) if counts else 0.0
    # 峰值拥塞 + 平均走线密度组合，避免不同规模 PCB 的归一化失真
    max_norm = max_count / max(1.0, 2.0 * max(1, signal_nets))
    mean_norm = mean_count / max(1.0, max(1, signal_nets) / 5.0)
    congestion = min(1.0, 0.5 * (max_norm + mean_norm)) if counts else 0.0
    completion = (routed_nets / signal_nets) if signal_nets else 1.0
    grid = [
        {
            "x": round(x0 + ix * cell, 3),
            "y": round(y0 + iy * cell, 3),
            "w": round(cell, 3),
            "h": round(cell, 3),
            "count": count,
        }
        for (ix, iy), count in sorted(counts.items())
        if count > 0
    ]
    return SimulatedRouting(
        routes=routes,
        vias=vias,
        completion_rate=completion,
        congestion=congestion,
        total_length_mm=total_length,
        via_count=len(vias),
        signal_net_count=signal_nets,
        routed_nets=routed_nets,
        max_cell_count=max_count,
        mean_cell_count=mean_count,
        cell_mm=cell,
        grid=grid,
    )
