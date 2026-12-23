# -*- coding: utf-8 -*-
"""统一的 PCB 数据模型。

所有坐标统一为毫米(mm)、Y 轴向下（与屏幕/EasyEDA 标准版 SVG 一致）。
EasyEDA Pro 使用 mil 且 Y 轴向上，在解析时转换为该统一坐标系。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Iterable

MIL_TO_MM = 0.0254
PX_TO_MM = 0.254  # EasyEDA 标准版：1 画布单位 = 10 mil = 0.254 mm


@dataclass
class Pad:
    number: str = ""
    x: float = 0.0
    y: float = 0.0
    width: float = 0.0
    height: float = 0.0
    rotation: float = 0.0
    net: str = ""
    shape: str = "RECT"
    component: str = ""
    layer: int | str = 11


@dataclass
class Component:
    id: str = ""
    designator: str = ""
    name: str = ""
    footprint: str = ""
    x: float = 0.0
    y: float = 0.0
    rotation: float = 0.0
    layer: int | str = 1
    width: float = 0.0
    height: float = 0.0
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    pads: list[Pad] = field(default_factory=list)
    silk: list[list[tuple[float, float]]] = field(default_factory=list)

    def contains(self, x: float, y: float, tol: float = 0.3) -> bool:
        x0, y0, x1, y1 = self.bbox
        return x0 - tol <= x <= x1 + tol and y0 - tol <= y <= y1 + tol


@dataclass
class Track:
    points: list[tuple[float, float]] = field(default_factory=list)
    width: float = 0.25
    layer: int | str = 1
    net: str = ""


@dataclass
class Via:
    x: float = 0.0
    y: float = 0.0
    diameter: float = 0.6
    hole: float = 0.3
    net: str = ""


@dataclass
class PcbBoard:
    project: str = ""
    name: str = ""
    uuid: str = ""
    source: str = ""
    components: list[Component] = field(default_factory=list)
    pads: list[Pad] = field(default_factory=list)
    tracks: list[Track] = field(default_factory=list)
    vias: list[Via] = field(default_factory=list)
    nets: list[str] = field(default_factory=list)
    outline: list[tuple[float, float]] = field(default_factory=list)

    def bounds(self) -> tuple[float, float, float, float]:
        """返回整板包围盒 (x0, y0, x1, y1)，单位 mm。"""
        xs: list[float] = []
        ys: list[float] = []
        for c in self.components:
            xs.extend((c.bbox[0], c.bbox[2]))
            ys.extend((c.bbox[1], c.bbox[3]))
        for p in self.pads:
            xs.append(p.x)
            ys.append(p.y)
        for t in self.tracks:
            for x, y in t.points:
                xs.append(x)
                ys.append(y)
        for v in self.vias:
            xs.append(v.x)
            ys.append(v.y)
        for x, y in self.outline:
            xs.append(x)
            ys.append(y)
        if not xs:
            return (0.0, 0.0, 100.0, 100.0)
        return (min(xs), min(ys), max(xs), max(ys))

    def hit_component(self, x: float, y: float) -> Component | None:
        """按面积从小到大命中元件，避免大封装挡住小封装。"""
        candidates = [c for c in self.components if c.contains(x, y)]
        if not candidates:
            return None
        return min(
            candidates,
            key=lambda c: (c.bbox[2] - c.bbox[0]) * (c.bbox[3] - c.bbox[1]),
        )


NET_PALETTE = (
    "#FF6B6B", "#4ECDC4", "#FFD166", "#A78BFA", "#69DB7C",
    "#74C0FC", "#FFA94D", "#F783AC", "#63E6BE", "#D0BFFF",
    "#FFE066", "#8CE99A", "#91A7FF", "#FFC9C9", "#66D9E8",
)


def net_color(net: str) -> str:
    """为每个网络生成稳定的区分色。"""
    if not net:
        return "#808080"
    h = 0
    for ch in net.encode("utf-8", errors="ignore"):
        h = (h * 31 + ch) & 0xFFFFFFFF
    return NET_PALETTE[h % len(NET_PALETTE)]


def update_component_bbox(comp: Component) -> None:
    """依据焊盘与丝印线段计算元件包围盒和宽高。"""
    xs: list[float] = []
    ys: list[float] = []
    for pad in comp.pads:
        w, h = pad.width, pad.height
        if abs((pad.rotation or comp.rotation) % 180 - 90) < 1e-3:
            w, h = h, w
        xs.extend((pad.x - w / 2, pad.x + w / 2))
        ys.extend((pad.y - h / 2, pad.y + h / 2))
    for line in comp.silk:
        for x, y in line:
            xs.append(x)
            ys.append(y)
    xs.append(comp.x)
    ys.append(comp.y)
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    # 给封装外框留一点余量，避免焊盘紧贴边框
    margin = 0.25
    comp.bbox = (x0 - margin, y0 - margin, x1 + margin, y1 + margin)
    comp.width = x1 - x0 + 2 * margin
    comp.height = y1 - y0 + 2 * margin


def ratsnest_edges(board: PcbBoard, net_filter: str = "") -> list[tuple[float, float, float, float, str]]:
    """为每个网络生成最小生成树飞线 (x1, y1, x2, y2, net)。"""
    groups: dict[str, list[Pad]] = {}
    for pad in board.pads:
        if not pad.net:
            continue
        if net_filter and pad.net != net_filter:
            continue
        groups.setdefault(pad.net, []).append(pad)

    edges: list[tuple[float, float, float, float, str]] = []
    for net, pads in groups.items():
        n = len(pads)
        if n < 2:
            continue
        # Prim 最小生成树，避免飞线在焊盘间交叉过多
        in_tree = [False] * n
        in_tree[0] = True
        for _ in range(n - 1):
            best = (math.inf, -1, -1)
            for i in range(n):
                if not in_tree[i]:
                    continue
                for j in range(n):
                    if in_tree[j]:
                        continue
                    d = (pads[i].x - pads[j].x) ** 2 + (pads[i].y - pads[j].y) ** 2
                    if d < best[0]:
                        best = (d, i, j)
            _, i, j = best
            if j < 0:
                break
            in_tree[j] = True
            edges.append((pads[i].x, pads[i].y, pads[j].x, pads[j].y, net))
    return edges


def flatten_points(values: Iterable[float]) -> list[tuple[float, float]]:
    """把 [x1, y1, x2, y2, ...] 转为点列表。"""
    nums = list(values)
    return [(nums[i], nums[i + 1]) for i in range(0, len(nums) - 1, 2)]
