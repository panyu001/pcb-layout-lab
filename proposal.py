# -*- coding: utf-8 -*-
"""布局提案格式、合法性校验与几何变换工具。

提案只描述「把哪些器件移动到哪里」，不直接操作嘉立创EDA；
校验器负责检查锁定件、板框、keepout、区域、重叠与相对位置约束。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any

from constraints import LayoutConstraints
from pcb_model import Component, PcbBoard, layer_visible


@dataclass
class Move:
    designator: str
    x: float
    y: float
    rotation: float | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"designator": self.designator, "x": self.x, "y": self.y}
        if self.rotation is not None:
            data["rotation"] = self.rotation
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Move":
        rot = data.get("rotation")
        return cls(
            designator=str(data.get("designator") or ""),
            x=float(data.get("x") or 0.0),
            y=float(data.get("y") or 0.0),
            rotation=float(rot) if rot is not None else None,
        )


@dataclass
class Proposal:
    version: int = 1
    board_uuid: str = ""
    algorithm: str = ""
    moves: list[Move] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "board_uuid": self.board_uuid,
            "algorithm": self.algorithm,
            "moves": [m.to_dict() for m in self.moves],
            "meta": self.meta,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | "Proposal") -> "Proposal":
        if isinstance(data, Proposal):
            return data
        if not isinstance(data, dict):
            raise ValueError("布局提案必须是 JSON 对象")
        return cls(
            version=int(data.get("version") or 1),
            board_uuid=str(data.get("board_uuid") or ""),
            algorithm=str(data.get("algorithm") or ""),
            moves=[Move.from_dict(m) for m in (data.get("moves") or []) if isinstance(m, dict)],
            meta=dict(data.get("meta") or {}),
        )


@dataclass
class ValidationResult:
    ok: bool
    issues: list[dict[str, Any]] = field(default_factory=list)
    overlap_pairs: list[tuple[str, str, float]] = field(default_factory=list)
    overlap_area: float = 0.0
    moved_count: int = 0
    moved_distance: float = 0.0
    target: dict[str, tuple[float, float, float]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "issue_count": len(self.issues),
            "issues": self.issues,
            "overlap_pairs": [
                {"a": a, "b": b, "area": round(area, 4)}
                for a, b, area in self.overlap_pairs
            ],
            "overlap_area": round(self.overlap_area, 4),
            "moved_count": self.moved_count,
            "moved_distance": round(self.moved_distance, 4),
        }


def board_bounds(board: PcbBoard) -> tuple[float, float, float, float]:
    """优先使用板框轮廓的包围盒，没有轮廓时退回整板包围盒。"""
    if len(board.outline) >= 2:
        xs = [p[0] for p in board.outline]
        ys = [p[1] for p in board.outline]
        return (min(xs), min(ys), max(xs), max(ys))
    return board.bounds()


def _rotate(dx: float, dy: float, deg: float) -> tuple[float, float]:
    if abs(deg) < 1e-9:
        return dx, dy
    rad = math.radians(deg)
    c, s = math.cos(rad), math.sin(rad)
    return dx * c - dy * s, dx * s + dy * c


def target_state(board: PcbBoard, proposal: Proposal | dict | None = None) -> dict[str, tuple[float, float, float]]:
    """返回每个位号的目标 (x, y, rotation)。"""
    target: dict[str, tuple[float, float, float]] = {
        c.designator: (c.x, c.y, c.rotation) for c in board.components
    }
    if proposal is None:
        return target
    prop = Proposal.from_dict(proposal)
    for move in prop.moves:
        if move.designator not in target:
            continue
        ox, oy, orot = target[move.designator]
        target[move.designator] = (
            move.x,
            move.y,
            orot if move.rotation is None else move.rotation,
        )
    return target


def transformed_bbox(
    comp: Component, x: float, y: float, rotation: float
) -> tuple[float, float, float, float]:
    """把元件原始包围盒按目标位置/旋转进行变换。"""
    x0, y0, x1, y1 = comp.bbox
    delta = rotation - comp.rotation
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    pts = []
    for cx, cy in corners:
        rx, ry = _rotate(cx - comp.x, cy - comp.y, delta)
        pts.append((rx + x, ry + y))
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def transform_pad_position(
    comp: Component, pad_x: float, pad_y: float, x: float, y: float, rotation: float
) -> tuple[float, float]:
    """把焊盘从原始坐标变换到元件目标位置/旋转后的坐标。"""
    delta = rotation - comp.rotation
    rx, ry = _rotate(pad_x - comp.x, pad_y - comp.y, delta)
    return (rx + x, ry + y)


def _rect_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    return w * h


def _rect_intersects(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])


def validate_proposal(
    board: PcbBoard,
    proposal: Proposal | dict | None,
    constraints: LayoutConstraints | None = None,
) -> ValidationResult:
    """校验布局提案是否满足锁定、板框、keepout、区域、重叠与相对位置约束。"""
    constraints = constraints or LayoutConstraints()
    prop = Proposal.from_dict(proposal) if proposal is not None else Proposal()
    target = target_state(board, prop)
    issues: list[dict[str, Any]] = []

    known = {c.designator for c in board.components}
    for move in prop.moves:
        if move.designator not in known:
            issues.append({
                "type": "unknown_designator",
                "designator": move.designator,
                "message": f"提案包含不存在的位号：{move.designator}",
            })

    bx0, by0, bx1, by1 = board_bounds(board)
    cx_board, cy_board = (bx0 + bx1) / 2, (by0 + by1) / 2
    inner = (
        bx0 + constraints.board_margin,
        by0 + constraints.board_margin,
        bx1 - constraints.board_margin,
        by1 - constraints.board_margin,
    )

    bboxes: dict[str, tuple[float, float, float, float]] = {}
    moved_count = 0
    moved_distance = 0.0
    eps = 1e-3

    for comp in board.components:
        des = comp.designator
        tx, ty, trot = target[des]
        bbox = transformed_bbox(comp, tx, ty, trot)
        bboxes[des] = bbox

        moved = (
            abs(tx - comp.x) > eps
            or abs(ty - comp.y) > eps
            or abs(trot - comp.rotation) > eps
        )
        if moved:
            moved_count += 1
            moved_distance += math.hypot(tx - comp.x, ty - comp.y)
            if constraints.is_locked(des):
                issues.append({
                    "type": "locked_moved",
                    "designator": des,
                    "message": f"锁定器件 {des} 被移动（{comp.x:.2f},{comp.y:.2f} → {tx:.2f},{ty:.2f}）",
                })

        # 板框内（含边距）
        if bbox[0] < inner[0] - eps or bbox[1] < inner[1] - eps or bbox[2] > inner[2] + eps or bbox[3] > inner[3] + eps:
            issues.append({
                "type": "out_of_bounds",
                "designator": des,
                "message": f"器件 {des} 超出板框安全区域",
                "bbox": [round(v, 3) for v in bbox],
            })

        # 禁布区
        for idx, ko in enumerate(constraints.keepouts):
            if len(ko) == 4 and _rect_intersects(bbox, (ko[0], ko[1], ko[2], ko[3])):
                issues.append({
                    "type": "keepout",
                    "designator": des,
                    "keepout": idx,
                    "message": f"器件 {des} 落入禁布区 #{idx}",
                })

        # 区域约束
        area = constraints.area_for(des)
        if area:
            kind = str(area.get("kind") or "").lower()
            ok_area = True
            if kind == "left":
                ok_area = tx <= cx_board
            elif kind == "right":
                ok_area = tx >= cx_board
            elif kind == "top":
                ok_area = ty <= cy_board
            elif kind == "bottom":
                ok_area = ty >= cy_board
            elif kind == "rect":
                rect = area.get("rect") or []
                ok_area = len(rect) == 4 and rect[0] <= tx <= rect[2] and rect[1] <= ty <= rect[3]
            if not ok_area:
                issues.append({
                    "type": "area",
                    "designator": des,
                    "area": area,
                    "message": f"器件 {des} 不满足区域约束（{kind}）",
                })

    # 重叠检测（不同板层/不同面允许重叠，只检查同一层的器件）
    comp_by_des = {c.designator: c for c in board.components}
    des_list = [c.designator for c in board.components]
    overlap_pairs: list[tuple[str, str, float]] = []
    overlap_area = 0.0
    for i in range(len(des_list)):
        a = des_list[i]
        ba = bboxes[a]
        for j in range(i + 1, len(des_list)):
            b = des_list[j]
            if comp_by_des[a].layer != comp_by_des[b].layer:
                continue
            area = _rect_overlap(ba, bboxes[b])
            if area > 0.02:
                overlap_pairs.append((a, b, area))
                overlap_area += area
                issues.append({
                    "type": "overlap",
                    "designators": [a, b],
                    "area": round(area, 4),
                    "message": f"器件 {a} 与 {b} 重叠 {area:.3f} mm²",
                })

    # 相对位置约束
    by_des = {c.designator: c for c in board.components}
    for rel in constraints.relative:
        if rel.a not in target or rel.b not in target:
            continue
        ax, ay, _ = target[rel.a]
        bx, by, _ = target[rel.b]
        dist = math.hypot(ax - bx, ay - by)
        ok_rel = dist <= rel.max_dist + 1e-6
        if ok_rel and rel.direction:
            d = rel.direction.lower()
            if d == "left":
                ok_rel = ax <= bx
            elif d == "right":
                ok_rel = ax >= bx
            elif d == "above":
                ok_rel = ay <= by
            elif d == "below":
                ok_rel = ay >= by
        if not ok_rel:
            issues.append({
                "type": "relative",
                "designators": [rel.a, rel.b],
                "distance": round(dist, 3),
                "message": f"{rel.a} 与 {rel.b} 不满足相对位置约束（距离 {dist:.2f} mm，限制 {rel.max_dist} mm）",
            })

    return ValidationResult(
        ok=len(issues) == 0,
        issues=issues,
        overlap_pairs=overlap_pairs,
        overlap_area=overlap_area,
        moved_count=moved_count,
        moved_distance=moved_distance,
        target=target,
    )


def draw_proposal_overlay(
    png_bytes: bytes,
    board: PcbBoard,
    proposal: Proposal,
    viewport: Any,
    invalid_designators: set[str] | None = None,
    show_labels: bool | None = None,
    mirror_center_x: float | None = None,
    view_side: str = "all",
) -> bytes:
    """在已渲染的 PCB 位图上叠加提案：原位置灰框、目标位置绿/红框、移动箭头与位号。"""
    import io

    from PIL import Image, ImageDraw, ImageFont

    img = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    w, h = img.size
    by_des = {c.designator: c for c in board.components}
    invalid = invalid_designators or set()
    if show_labels is None:
        show_labels = len(proposal.moves) <= 60
    font = ImageFont.load_default()

    def to_screen(x: float, y: float):
        if mirror_center_x is not None:
            x = 2 * mirror_center_x - x
        return viewport.to_screen(x, y, w, h)

    def rect_screen(bbox):
        x0, y0 = to_screen(bbox[0], bbox[1])
        x1, y1 = to_screen(bbox[2], bbox[3])
        return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))

    for move in proposal.moves:
        comp = by_des.get(move.designator)
        if comp is None or not layer_visible(comp.layer, view_side):
            continue
        rot = comp.rotation if move.rotation is None else move.rotation
        orig_box = comp.bbox
        target_box = transformed_bbox(comp, move.x, move.y, rot)
        if (
            abs(move.x - comp.x) <= 0.05
            and abs(move.y - comp.y) <= 0.05
            and abs(rot - comp.rotation) <= 0.05
        ):
            continue
        is_bad = move.designator in invalid
        color = (255, 92, 92, 235) if is_bad else (61, 214, 140, 235)
        arrow_color = (255, 120, 120, 220) if is_bad else (255, 224, 102, 220)

        draw.rectangle(rect_screen(orig_box), outline=(150, 170, 190, 120), width=1)
        draw.rectangle(rect_screen(target_box), outline=color, width=2)

        ox, oy = to_screen(comp.x, comp.y)
        tx, ty = to_screen(move.x, move.y)
        if math.hypot(tx - ox, ty - oy) > 2.0:
            draw.line((ox, oy, tx, ty), fill=arrow_color, width=2)
            ang = math.atan2(ty - oy, tx - ox)
            for delta in (math.radians(155), math.radians(-155)):
                hx = tx + 7 * math.cos(ang + delta)
                hy = ty + 7 * math.sin(ang + delta)
                draw.line((tx, ty, hx, hy), fill=arrow_color, width=2)
        if show_labels:
            bx0, by0, _, _ = rect_screen(target_box)
            draw.text((bx0 + 2, by0 - 10), move.designator, fill=color, font=font)

    out = Image.alpha_composite(img, layer).convert("RGB")
    buf = io.BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()
