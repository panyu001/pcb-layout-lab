# -*- coding: utf-8 -*-
"""使用 Pillow 将 PCB 布局与网络绘制成位图，供 Flet 右侧显示框展示。"""

from __future__ import annotations

from dataclasses import dataclass, field
import io
import math
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from pcb_model import PcbBoard, layer_side, layer_visible, net_color, normalize_side, ratsnest_edges

BG = "#0B1016"
BOARD_FILL = "#10261E"
BOARD_EDGE = "#3DD68C"
GRID = "#1B2733"
COMP_FILL = "#162736"
COMP_EDGE = "#57C7FF"
COMP_BOTTOM = "#FF9F43"
SILK = "#DCE7F0"
COPPER = "#E8B94A"
TEXT = "#EDF4FA"
SELECTED = "#FFE066"


@dataclass
class RenderOptions:
    show_components: bool = True
    show_pads: bool = True
    show_tracks: bool = True
    show_ratsnest: bool = True
    show_designators: bool = True
    show_net_names: bool = False
    show_grid: bool = True
    highlight_net: str = ""
    selected_component: str = ""
    view_side: str = "all"          # all / front / back
    mirror_back: bool = False       # 反面视图是否水平镜像（模拟翻板）
    show_layer_legend: bool = True
    show_simulated_routing: bool = False
    show_congestion: bool = False


@dataclass
class Viewport:
    scale: float = 8.0  # 像素 / 毫米
    cx: float = 50.0    # 画布中心对应的板坐标 X (mm)
    cy: float = 32.5    # 画布中心对应的板坐标 Y (mm)

    def to_screen(self, x: float, y: float, w: int, h: int) -> tuple[float, float]:
        return (w / 2 + (x - self.cx) * self.scale, h / 2 + (y - self.cy) * self.scale)

    def to_world(self, sx: float, sy: float, w: int, h: int) -> tuple[float, float]:
        return (self.cx + (sx - w / 2) / self.scale, self.cy + (sy - h / 2) / self.scale)


@dataclass
class RenderResult:
    png: bytes
    width: int
    height: int
    viewport: Viewport
    hit_boxes: list[tuple[str, tuple[float, float, float, float]]] = field(default_factory=list)
    pad_boxes: list[tuple[str, tuple[float, float, float, float]]] = field(default_factory=list)

    def hit_component(self, sx: float, sy: float) -> str | None:
        best = None
        best_area = float("inf")
        for name, (x0, y0, x1, y1) in self.hit_boxes:
            if x0 - 2 <= sx <= x1 + 2 and y0 - 2 <= sy <= y1 + 2:
                area = (x1 - x0) * (y1 - y0)
                if area < best_area:
                    best_area = area
                    best = name
        return best

    def hit_net(self, sx: float, sy: float) -> str | None:
        """命中焊盘时返回其网络名，用于点击高亮网络。"""
        best = None
        best_d = 10.0
        for net, (x0, y0, x1, y1) in self.pad_boxes:
            if not net:
                continue
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            d = math.hypot(sx - cx, sy - cy)
            r = max((x1 - x0), (y1 - y0)) / 2 + 4
            if d <= r and d < best_d:
                best_d = d
                best = net
        return best


def fit_viewport(board: PcbBoard, width: int, height: int, margin: float = 0.80) -> Viewport:
    x0, y0, x1, y1 = board.bounds()
    bw = max(x1 - x0, 1.0)
    bh = max(y1 - y0, 1.0)
    scale = min(width * margin / bw, height * margin / bh)
    scale = max(0.3, min(scale, 300.0))
    return Viewport(scale=scale, cx=(x0 + x1) / 2, cy=(y0 + y1) / 2)


_FONT_CACHE: dict[tuple[int, bool], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def _font(size: int, bold: bool = False):
    size = max(8, int(size))
    key = (size, bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    candidates = (
        [r"C:\Windows\Fonts\consolab.ttf", r"C:\Windows\Fonts\arialbd.ttf"]
        if bold else
        [r"C:\Windows\Fonts\consola.ttf", r"C:\Windows\Fonts\arial.ttf"]
    )
    font = None
    for path in candidates:
        if Path(path).is_file():
            try:
                font = ImageFont.truetype(path, size)
                break
            except OSError:
                pass
    if font is None:
        try:
            font = ImageFont.load_default(size=size)
        except TypeError:
            font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


def _hex_rgb(color: str) -> tuple[int, int, int]:
    color = color.lstrip("#")
    return (int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16))


def _dim(color: str, factor: float = 0.30) -> str:
    r, g, b = _hex_rgb(color)
    br, bg, bb = _hex_rgb(BG)
    return "#%02X%02X%02X" % (
        int(br + (r - br) * factor),
        int(bg + (g - bg) * factor),
        int(bb + (b - bb) * factor),
    )


def _dashed_line(draw: ImageDraw.ImageDraw, p1, p2, fill, width=1, dash=6, gap=4):
    x1, y1 = p1
    x2, y2 = p2
    dist = math.hypot(x2 - x1, y2 - y1)
    if dist < 0.5:
        return
    ux, uy = (x2 - x1) / dist, (y2 - y1) / dist
    pos = 0.0
    while pos < dist:
        end = min(pos + dash, dist)
        draw.line(
            ((x1 + ux * pos, y1 + uy * pos), (x1 + ux * end, y1 + uy * end)),
            fill=fill, width=width,
        )
        pos += dash + gap


def _grid_step(scale: float) -> float:
    for step in (0.5, 1, 2, 5, 10, 20, 50, 100):
        if step * scale >= 42:
            return step
    return 100.0


def _heat_color(ratio: float) -> str:
    """拥塞热力图配色：深绿 -> 黄 -> 红，并与板底色混合。"""
    ratio = max(0.0, min(1.0, ratio))
    stops = [
        (0.0, (16, 38, 30)),
        (0.35, (42, 96, 58)),
        (0.65, (170, 130, 40)),
        (1.0, (200, 62, 62)),
    ]
    for (r0, c0), (r1, c1) in zip(stops, stops[1:]):
        if ratio <= r1:
            t = (ratio - r0) / max(1e-9, r1 - r0)
            rgb = tuple(int(c0[i] + (c1[i] - c0[i]) * t) for i in range(3))
            return "#%02X%02X%02X" % rgb
    return "#C83E3E"


def render_board(
    board: PcbBoard,
    width: int,
    height: int,
    viewport: Viewport,
    options: RenderOptions | None = None,
    routing: Any | None = None,
    exclude_components: set[str] | None = None,
) -> RenderResult:
    width = max(120, int(width))
    height = max(120, int(height))
    options = options or RenderOptions()
    img = Image.new("RGB", (width, height), BG)
    draw = ImageDraw.Draw(img)
    sc = viewport.scale
    side = normalize_side(options.view_side)
    mirror = side == "back" and options.mirror_back
    bx0, _, bx1, _ = board.bounds()
    mirror_cx = (bx0 + bx1) / 2

    def to_s(x: float, y: float, w: int, h: int) -> tuple[float, float]:
        if mirror:
            x = 2 * mirror_cx - x
        return viewport.to_screen(x, y, w, h)

    # 网格
    if options.show_grid:
        step = _grid_step(sc)
        x0, y0, x1, y1 = board.bounds()
        start_x = math.floor((x0 - 30) / step) * step
        end_x = math.ceil((x1 + 30) / step) * step
        start_y = math.floor((y0 - 30) / step) * step
        end_y = math.ceil((y1 + 30) / step) * step
        x = start_x
        while x <= end_x:
            sx, _ = to_s(x, 0, width, height)
            if 0 <= sx <= width:
                draw.line([(sx, 0), (sx, height)], fill=GRID, width=1)
            x += step
        y = start_y
        while y <= end_y:
            _, sy = to_s(0, y, width, height)
            if 0 <= sy <= height:
                draw.line([(0, sy), (width, sy)], fill=GRID, width=1)
            y += step

    # 板框
    if len(board.outline) >= 3:
        poly = [to_s(x, y, width, height) for x, y in board.outline]
        draw.polygon(poly, fill=BOARD_FILL)
        draw.line(poly + [poly[0]], fill=BOARD_EDGE, width=2, joint="curve")

    hl = options.highlight_net
    exclude = set(exclude_components or ())
    excluded_nets = {
        p.net for p in board.pads if p.component in exclude and p.net
    } if exclude else set()
    edges = ratsnest_edges(board, hl) if options.show_ratsnest else []
    if excluded_nets:
        edges = [e for e in edges if e[4] not in excluded_nets]

    # 网络飞线（ ratsnest ）
    if options.show_ratsnest:
        for x1, y1, x2, y2, net in edges:
            color = net_color(net) if (not hl or net == hl) else _dim(net_color(net), 0.18)
            _dashed_line(
                draw, to_s(x1, y1, width, height), to_s(x2, y2, width, height),
                fill=color, width=2 if net == hl else 1, dash=max(4, int(sc * 0.6)), gap=max(3, int(sc * 0.4)),
            )

    # 拥塞热力图（模拟走线统计）
    if routing is not None and options.show_congestion and getattr(routing, "grid", None):
        max_count = max(1, int(getattr(routing, "max_cell_count", 1) or 1))
        for cell in routing.grid:
            ratio = min(1.0, float(cell.get("count", 0)) / max_count)
            x0c, y0c = to_s(cell["x"], cell["y"], width, height)
            x1c, y1c = to_s(cell["x"] + cell["w"], cell["y"] + cell["h"], width, height)
            draw.rectangle(
                (min(x0c, x1c), min(y0c, y1c), max(x0c, x1c), max(y0c, y1c)),
                fill=_heat_color(ratio),
            )

    # 已布线走线
    if options.show_tracks:
        for track in board.tracks:
            if not layer_visible(track.layer, side):
                continue
            pts = [to_s(x, y, width, height) for x, y in track.points]
            if len(pts) < 2:
                continue
            lw = max(1, int(track.width * sc))
            color = net_color(track.net) if (not hl or track.net == hl) else _dim(net_color(track.net), 0.22)
            if layer_side(track.layer) == "bottom":
                for a, b in zip(pts, pts[1:]):
                    _dashed_line(draw, a, b, color, width=lw, dash=9, gap=4)
            else:
                draw.line(pts, fill=color, width=lw, joint="curve")

    # 模拟走线（仅预览，不写回 EDA）
    if routing is not None and options.show_simulated_routing:
        for route in getattr(routing, "routes", []) or []:
            if excluded_nets and route.net in excluded_nets:
                continue
            if not layer_visible(route.layer, side):
                continue
            pts = [to_s(x, y, width, height) for x, y in route.points]
            if len(pts) < 2:
                continue
            lw = max(2, int(route.width * sc * 1.2))
            color = net_color(route.net) if (not hl or route.net == hl) else _dim(net_color(route.net), 0.35)
            if layer_side(route.layer) == "bottom":
                for a, b in zip(pts, pts[1:]):
                    _dashed_line(draw, a, b, color, width=lw, dash=7, gap=3)
            else:
                draw.line(pts, fill=color, width=lw, joint="curve")
        for vx, vy, _net in getattr(routing, "vias", []) or []:
            sx, sy = to_s(vx, vy, width, height)
            draw.ellipse((sx - 3, sy - 3, sx + 3, sy + 3), fill="#FFE066", outline="#0B1016")

    # 过孔
    if options.show_pads:
        for via in board.vias:
            sx, sy = to_s(via.x, via.y, width, height)
            r = max(2.0, via.diameter * sc / 2)
            hr = max(0.8, via.hole * sc / 2)
            color = net_color(via.net) if (not hl or via.net == hl) else _dim(net_color(via.net), 0.25)
            draw.ellipse((sx - r, sy - r, sx + r, sy + r), fill=color)
            draw.ellipse((sx - hr, sy - hr, sx + hr, sy + hr), fill=BG)

    # 元件封装与丝印
    hit_boxes: list[tuple[str, tuple[float, float, float, float]]] = []
    label_font = _font(12, bold=True)
    if options.show_components:
        for comp in board.components:
            if comp.designator in exclude or not layer_visible(comp.layer, side):
                continue
            x0, y0, x1, y1 = comp.bbox
            p0 = to_s(x0, y0, width, height)
            p1 = to_s(x1, y1, width, height)
            rx0, rx1 = sorted((p0[0], p1[0]))
            ry0, ry1 = sorted((p0[1], p1[1]))
            selected = comp.designator == options.selected_component
            edge = SELECTED if selected else (COMP_BOTTOM if layer_side(comp.layer) == "bottom" else COMP_EDGE)
            fill = "#2A3520" if selected else COMP_FILL
            draw.rectangle((rx0, ry0, rx1, ry1), fill=fill, outline=edge, width=3 if selected else 1)
            for line in comp.silk:
                pts = [to_s(x, y, width, height) for x, y in line]
                if len(pts) >= 2:
                    draw.line(pts, fill=SILK, width=1)
            hit_boxes.append((comp.designator, (rx0, ry0, rx1, ry1)))

    # 焊盘
    pad_boxes: list[tuple[str, tuple[float, float, float, float]]] = []
    if options.show_pads:
        pad_font = _font(8)
        for pad in board.pads:
            if pad.component in exclude or not layer_visible(pad.layer, side):
                continue
            sx, sy = to_s(pad.x, pad.y, width, height)
            pw = max(2.0, pad.width * sc)
            ph = max(2.0, pad.height * sc)
            if abs(pad.rotation % 180 - 90) < 1e-3:
                pw, ph = ph, pw
            color = net_color(pad.net) if (not hl or pad.net == hl) else _dim(COPPER, 0.35)
            if not pad.net:
                color = COPPER
            box = (sx - pw / 2, sy - ph / 2, sx + pw / 2, sy + ph / 2)
            pad_boxes.append((pad.net, box))
            if pad.shape.upper() in ("ELLIPSE", "OVAL", "CIRCLE"):
                draw.ellipse(box, fill=color)
            else:
                draw.rectangle(box, fill=color)
            if pw > 26 and ph > 18:
                draw.text((sx - 3, sy - 5), pad.number, font=pad_font, fill="#0B1016")

    # 位号绘制在最上层，避免被焊盘遮挡
    if options.show_components and options.show_designators:
        for comp in board.components:
            if comp.designator in exclude or not layer_visible(comp.layer, side):
                continue
            x0, y0, x1, y1 = comp.bbox
            p0 = to_s(x0, y0, width, height)
            p1 = to_s(x1, y1, width, height)
            selected = comp.designator == options.selected_component
            tx, ty = min(p0[0], p1[0]) + 2, min(p0[1], p1[1]) - 15
            if ty < 2:
                ty = min(p0[1], p1[1]) + 2
            tw = int(draw.textlength(comp.designator, font=label_font)) + 6
            draw.rectangle((tx, ty, tx + tw, ty + 15), fill="#0B1016" if not selected else "#3A3410")
            draw.text((tx + 3, ty + 1), comp.designator, font=label_font,
                      fill=SELECTED if selected else TEXT)

    # 网络名标注
    if options.show_net_names and edges:
        net_font = _font(9)
        drawn: set[str] = set()
        for x1, y1, x2, y2, net in edges:
            if net in drawn:
                continue
            drawn.add(net)
            mx, my = to_s((x1 + x2) / 2, (y1 + y2) / 2, width, height)
            color = net_color(net) if (not hl or net == hl) else _dim(net_color(net), 0.4)
            draw.text((mx + 4, my - 12), net, font=net_font, fill=color)

    # 左上角网络图例（跟随「网络名」开关）
    if options.show_net_names and board.nets:
        legend_font = _font(10)
        counts = {n: sum(1 for p in board.pads if p.net == n) for n in board.nets}
        shown = sorted(board.nets, key=lambda n: -counts.get(n, 0))[:8]
        lx, ly = 10, 10
        draw.rectangle((lx - 4, ly - 4, lx + 116, ly + 18 * len(shown) + 4), fill="#101821")
        draw.text((lx, ly), "NETS", font=_font(11, bold=True), fill=TEXT)
        ly += 17
        for net in shown:
            color = net_color(net) if (not hl or net == hl) else _dim(net_color(net), 0.4)
            draw.rectangle((lx, ly + 2, lx + 10, ly + 11), fill=color)
            draw.text((lx + 16, ly), f"{net} ({counts.get(net, 0)})", font=legend_font, fill=color)
            ly += 18

    # 右上角视图标签
    if options.show_layer_legend:
        view_label = {"all": "全部层", "front": "正面 / 顶层", "back": "反面 / 底层"}.get(side, "全部层")
        if side == "back" and mirror:
            view_label += "（镜像）"
        if routing is not None and options.show_simulated_routing:
            view_label += " · 模拟走线"
        vf = _font(10)
        vw = int(draw.textlength(view_label, font=vf)) + 12
        vx = width - vw - 10
        draw.rectangle((vx, 10, vx + vw, 30), fill="#101821", outline="#2A394B")
        draw.text((vx + 6, 13), view_label, font=vf, fill="#8FA4B8")

    # 右下角比例尺
    scale_step = _grid_step(sc)
    bar_px = scale_step * sc
    bx1 = width - 18
    by1 = height - 16
    draw.line([(bx1 - bar_px, by1), (bx1, by1)], fill="#8FA4B8", width=2)
    draw.line([(bx1 - bar_px, by1 - 4), (bx1 - bar_px, by1 + 4)], fill="#8FA4B8", width=2)
    draw.line([(bx1, by1 - 4), (bx1, by1 + 4)], fill="#8FA4B8", width=2)
    draw.text((bx1 - bar_px, by1 - 20), f"{scale_step:g} mm", font=_font(10), fill="#8FA4B8")

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return RenderResult(
        png=buf.getvalue(), width=width, height=height,
        viewport=viewport, hit_boxes=hit_boxes, pad_boxes=pad_boxes,
    )


def render_component_sprite(
    board: PcbBoard,
    designator: str,
    width: int,
    height: int,
    viewport: Viewport,
    options: RenderOptions | None = None,
) -> tuple[bytes, float, float, int, int] | None:
    """把单个元器件（封装、焊盘、位号）渲染成透明精灵图，供拖动时局部移动。"""
    width = max(120, int(width))
    height = max(120, int(height))
    options = options or RenderOptions()
    comp = next((c for c in board.components if c.designator == designator), None)
    if comp is None:
        return None
    sc = viewport.scale
    side = normalize_side(options.view_side)
    mirror = side == "back" and options.mirror_back
    bx0, _, bx1, _ = board.bounds()
    mirror_cx = (bx0 + bx1) / 2

    def to_s(x: float, y: float) -> tuple[float, float]:
        if mirror:
            x = 2 * mirror_cx - x
        return viewport.to_screen(x, y, width, height)

    if not layer_visible(comp.layer, side):
        return None
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    hl = options.highlight_net

    x0, y0, x1, y1 = comp.bbox
    p0 = to_s(x0, y0)
    p1 = to_s(x1, y1)
    rx0, rx1 = sorted((p0[0], p1[0]))
    ry0, ry1 = sorted((p0[1], p1[1]))
    draw.rectangle((rx0, ry0, rx1, ry1), fill="#2A3520", outline=SELECTED, width=3)
    for line in comp.silk:
        pts = [to_s(x, y) for x, y in line]
        if len(pts) >= 2:
            draw.line(pts, fill=SILK, width=1)

    if options.show_pads:
        pad_font = _font(8)
        for pad in board.pads:
            if pad.component != designator or not layer_visible(pad.layer, side):
                continue
            sx, sy = to_s(pad.x, pad.y)
            pw = max(2.0, pad.width * sc)
            ph = max(2.0, pad.height * sc)
            if abs(pad.rotation % 180 - 90) < 1e-3:
                pw, ph = ph, pw
            color = net_color(pad.net) if (not hl or pad.net == hl) else _dim(COPPER, 0.35)
            if not pad.net:
                color = COPPER
            box = (sx - pw / 2, sy - ph / 2, sx + pw / 2, sy + ph / 2)
            if pad.shape.upper() in ("ELLIPSE", "OVAL", "CIRCLE"):
                draw.ellipse(box, fill=color)
            else:
                draw.rectangle(box, fill=color)
            if pw > 26 and ph > 18:
                draw.text((sx - 3, sy - 5), pad.number, font=pad_font, fill="#0B1016")

    if options.show_components and options.show_designators:
        label_font = _font(12, bold=True)
        tx, ty = min(p0[0], p1[0]) + 2, min(p0[1], p1[1]) - 15
        if ty < 2:
            ty = min(p0[1], p1[1]) + 2
        tw = int(draw.textlength(comp.designator, font=label_font)) + 6
        draw.rectangle((tx, ty, tx + tw, ty + 15), fill="#3A3410")
        draw.text((tx + 3, ty + 1), comp.designator, font=label_font, fill=SELECTED)

    bbox = img.getbbox()
    if bbox is None:
        return None
    pad_px = 4
    cx0 = max(0, int(math.floor(bbox[0])) - pad_px)
    cy0 = max(0, int(math.floor(bbox[1])) - pad_px)
    cx1 = min(width, int(math.ceil(bbox[2])) + pad_px)
    cy1 = min(height, int(math.ceil(bbox[3])) + pad_px)
    if cx1 <= cx0 or cy1 <= cy0:
        return None
    crop = img.crop((cx0, cy0, cx1, cy1))
    buf = io.BytesIO()
    crop.save(buf, format="PNG")
    return buf.getvalue(), float(cx0), float(cy0), int(cx1 - cx0), int(cy1 - cy0)
