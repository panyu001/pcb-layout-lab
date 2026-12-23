# -*- coding: utf-8 -*-
"""布局算法插件接口与内置基线算法。

内置算法：
- noop: 不移动任何器件（零基线）
- jitter: 对未锁定器件做小幅随机扰动（用于测试校验器与指标）
- force_directed: 按信号网络引力 + 重叠斥力做简易力导向布局

外部算法插件约定：
    python your_algo.py --input project_data.json --output proposal.json
输出 JSON 需符合 proposal.Proposal 格式。
"""

from __future__ import annotations

import json
import math
import os
import random
import subprocess
import sys
import tempfile
from typing import Any, Callable

from constraints import LayoutConstraints
from pcb_model import PcbBoard
from proposal import Move, Proposal, board_bounds, transformed_bbox

AlgorithmFn = Callable[[PcbBoard, LayoutConstraints, dict[str, Any] | None, dict[str, Any]], Proposal]
_REGISTRY: dict[str, AlgorithmFn] = {}


def register(name: str):
    def decorator(fn: AlgorithmFn) -> AlgorithmFn:
        _REGISTRY[name] = fn
        return fn

    return decorator


def list_algorithms() -> list[str]:
    return sorted(_REGISTRY.keys())


def _inner_bounds(board: PcbBoard, constraints: LayoutConstraints):
    bx0, by0, bx1, by1 = board_bounds(board)
    m = constraints.board_margin
    return (bx0 + m, by0 + m, bx1 - m, by1 - m)


def _clamp_to_board(board: PcbBoard, comp, x: float, y: float, inner) -> tuple[float, float]:
    x0, y0, x1, y1 = comp.bbox
    left = comp.x - x0
    right = x1 - comp.x
    top = comp.y - y0
    bottom = y1 - comp.y
    lx, hx = inner[0] + left, inner[2] - right
    ly, hy = inner[1] + top, inner[3] - bottom
    if lx > hx:
        lx = hx = (inner[0] + inner[2]) / 2
    if ly > hy:
        ly = hy = (inner[1] + inner[3]) / 2
    return min(max(x, lx), hx), min(max(y, ly), hy)


def _signal_nets(board: PcbBoard, constraints: LayoutConstraints) -> dict[str, list[str]]:
    from metrics import is_global_net

    net_members: dict[str, set[str]] = {}
    for pad in board.pads:
        if pad.net and pad.component:
            net_members.setdefault(pad.net, set()).add(pad.component)
    out: dict[str, list[str]] = {}
    for net, members in net_members.items():
        if len(members) < 2:
            continue
        if is_global_net(net, len(members)):
            continue
        if len(members) > 10:
            continue
        out[net] = sorted(members)
    return out


@register("noop")
def algorithm_noop(board: PcbBoard, constraints: LayoutConstraints, dataset=None, params=None) -> Proposal:
    return Proposal(
        board_uuid=board.uuid,
        algorithm="noop",
        moves=[],
        meta={"note": "保持所有器件原位"},
    )


@register("jitter")
def algorithm_jitter(board: PcbBoard, constraints: LayoutConstraints, dataset=None, params=None) -> Proposal:
    params = params or {}
    seed = int(params.get("seed", 42))
    amplitude = float(params.get("amplitude_mm", 5.0))
    rng = random.Random(seed)
    inner = _inner_bounds(board, constraints)
    moves: list[Move] = []
    for comp in board.components:
        if constraints.is_locked(comp.designator):
            continue
        nx = comp.x + rng.uniform(-amplitude, amplitude)
        ny = comp.y + rng.uniform(-amplitude, amplitude)
        nx, ny = _clamp_to_board(board, comp, nx, ny, inner)
        if abs(nx - comp.x) > 0.01 or abs(ny - comp.y) > 0.01:
            moves.append(Move(comp.designator, round(nx, 4), round(ny, 4)))
    return Proposal(
        board_uuid=board.uuid,
        algorithm="jitter",
        moves=moves,
        meta={"seed": seed, "amplitude_mm": amplitude},
    )


@register("greedy_swap")
def algorithm_greedy_swap(board: PcbBoard, constraints: LayoutConstraints, dataset=None, params=None) -> Proposal:
    """交换未锁定器件的位置，以信号网络 HPWL 下降为目标，并保持同层无重叠。"""
    params = params or {}
    max_passes = int(params.get("passes", 2))
    min_gain = float(params.get("min_gain_mm", 0.5))
    comps = board.components
    by_des = {c.designator: c for c in comps}
    locked = {c.designator for c in comps if constraints.is_locked(c.designator)}
    nets = _signal_nets(board, constraints)
    comp_nets: dict[str, list[str]] = {c.designator: [] for c in comps}
    for net, members in nets.items():
        for des in members:
            if des in comp_nets:
                comp_nets[des].append(net)

    pos: dict[str, list[float]] = {c.designator: [c.x, c.y] for c in comps}
    rel_bbox = {
        c.designator: (c.bbox[0] - c.x, c.bbox[1] - c.y, c.bbox[2] - c.x, c.bbox[3] - c.y)
        for c in comps
    }
    layers = {c.designator: c.layer for c in comps}

    def bbox_at(des: str, x: float, y: float):
        rx0, ry0, rx1, ry1 = rel_bbox[des]
        return (x + rx0, y + ry0, x + rx1, y + ry1)

    def net_hpwl(net: str) -> float:
        members = nets[net]
        xs = [pos[d][0] for d in members]
        ys = [pos[d][1] for d in members]
        return (max(xs) - min(xs)) + (max(ys) - min(ys))

    net_cost = {net: net_hpwl(net) for net in nets}
    inner = _inner_bounds(board, constraints)

    def inside_board(des: str, x: float, y: float) -> bool:
        b = bbox_at(des, x, y)
        return (
            b[0] >= inner[0] - 1e-6
            and b[1] >= inner[1] - 1e-6
            and b[2] <= inner[2] + 1e-6
            and b[3] <= inner[3] + 1e-6
        )

    def overlap_area(des: str, x: float, y: float, skip: set[str]) -> float:
        b = bbox_at(des, x, y)
        total = 0.0
        layer = layers[des]
        for other in comps:
            od = other.designator
            if od == des or od in skip or layers[od] != layer:
                continue
            ob = bbox_at(od, pos[od][0], pos[od][1])
            w = min(b[2], ob[2]) - max(b[0], ob[0])
            h = min(b[3], ob[3]) - max(b[1], ob[1])
            if w > 0 and h > 0:
                total += w * h
        return total

    unlocked = [c.designator for c in comps if c.designator not in locked]
    for _ in range(max_passes):
        improved = False
        for i in range(len(unlocked)):
            da = unlocked[i]
            for j in range(i + 1, len(unlocked)):
                db = unlocked[j]
                pa, pb = pos[da], pos[db]
                if abs(pa[0] - pb[0]) < 1e-6 and abs(pa[1] - pb[1]) < 1e-6:
                    continue
                affected = set(comp_nets[da]) | set(comp_nets[db])
                old_hpwl = sum(net_cost[n] for n in affected)

                # 模拟交换位置
                pos[da], pos[db] = list(pb), list(pa)
                if not inside_board(da, pos[da][0], pos[da][1]) or not inside_board(db, pos[db][0], pos[db][1]):
                    pos[da], pos[db] = pa, pb
                    continue
                new_cost = {n: net_hpwl(n) for n in affected}
                new_hpwl = sum(new_cost.values())

                # 交换后同层重叠检查（只检查 a/b 与其它器件，以及 a 与 b）
                skip = {da, db}
                new_ov = overlap_area(da, pos[da][0], pos[da][1], skip) + overlap_area(
                    db, pos[db][0], pos[db][1], skip
                )
                if layers[da] == layers[db]:
                    ba = bbox_at(da, pos[da][0], pos[da][1])
                    bb = bbox_at(db, pos[db][0], pos[db][1])
                    w = min(ba[2], bb[2]) - max(ba[0], bb[0])
                    h = min(ba[3], bb[3]) - max(ba[1], bb[1])
                    if w > 0 and h > 0:
                        new_ov += w * h

                if new_ov > 0.02 or (old_hpwl - new_hpwl) < min_gain:
                    pos[da], pos[db] = pa, pb
                    continue
                net_cost.update(new_cost)
                improved = True
        if not improved:
            break

    moves: list[Move] = []
    for comp in comps:
        des = comp.designator
        if des in locked:
            continue
        nx, ny = pos[des]
        if abs(nx - comp.x) > 0.05 or abs(ny - comp.y) > 0.05:
            moves.append(Move(des, round(nx, 4), round(ny, 4)))
    return Proposal(
        board_uuid=board.uuid,
        algorithm="greedy_swap",
        moves=moves,
        meta={"passes": max_passes, "min_gain_mm": min_gain, "signal_nets": len(nets)},
    )


def _separate_overlaps(
    comps,
    pos: dict[str, list[float]],
    locked: set[str],
    board: PcbBoard,
    inner,
    max_rounds: int = 800,
    strength: float = 0.8,
    gap: float = 0.08,
) -> None:
    """迭代推开同层重叠的器件包围盒；锁定件保持不动。"""
    for _ in range(max_rounds):
        moved_any = False
        for i in range(len(comps)):
            a = comps[i]
            da = a.designator
            for j in range(i + 1, len(comps)):
                b = comps[j]
                db = b.designator
                if a.layer != b.layer:
                    continue
                ba = transformed_bbox(a, pos[da][0], pos[da][1], a.rotation)
                bb = transformed_bbox(b, pos[db][0], pos[db][1], b.rotation)
                ox = min(ba[2], bb[2]) - max(ba[0], bb[0])
                oy = min(ba[3], bb[3]) - max(ba[1], bb[1])
                if ox <= 0.005 or oy <= 0.005:
                    continue
                moved_any = True
                a_locked = da in locked
                b_locked = db in locked
                if a_locked and b_locked:
                    continue

                def push(axis: str) -> float:
                    if axis == "x":
                        total = (ox + gap) * strength
                        dx = total if pos[da][0] <= pos[db][0] else -total
                        dy = 0.0
                    else:
                        total = (oy + gap) * strength
                        dx = 0.0
                        dy = total if pos[da][1] <= pos[db][1] else -total
                    old_a = list(pos[da])
                    old_b = list(pos[db])
                    if a_locked:
                        pos[db][0] += dx * 2
                        pos[db][1] += dy * 2
                    elif b_locked:
                        pos[da][0] -= dx * 2
                        pos[da][1] -= dy * 2
                    else:
                        pos[da][0] -= dx
                        pos[da][1] -= dy
                        pos[db][0] += dx
                        pos[db][1] += dy
                    for d, c in ((da, a), (db, b)):
                        if d in locked:
                            continue
                        nx, ny = _clamp_to_board(board, c, pos[d][0], pos[d][1], inner)
                        pos[d][0], pos[d][1] = nx, ny
                    return abs(pos[da][0] - old_a[0]) + abs(pos[da][1] - old_a[1]) + \
                        abs(pos[db][0] - old_b[0]) + abs(pos[db][1] - old_b[1])

                # 优先沿重叠较小的轴推开；若被板框/锁定件挡住，则改走另一个轴
                first = "x" if ox < oy else "y"
                if push(first) < 1e-4:
                    push("y" if first == "x" else "x")
        if not moved_any:
            break


@register("force_directed")
def algorithm_force_directed(board: PcbBoard, constraints: LayoutConstraints, dataset=None, params=None) -> Proposal:
    """按信号网络引力聚拢，并用重叠斥力把器件推开；锁定件保持不动。"""
    params = params or {}
    iterations = int(params.get("iterations", 100))
    attraction = float(params.get("attraction", 0.08))
    max_step = float(params.get("max_step_mm", 2.0))
    repulsion = float(params.get("repulsion", 0.55))
    pull_origin = float(params.get("pull_origin", 0.08))
    min_spacing = float(params.get("min_spacing_mm", 8.0))
    spacing_strength = float(params.get("spacing_strength", 0.2))

    comps = board.components
    by_des = {c.designator: c for c in comps}
    locked = {c.designator for c in comps if constraints.is_locked(c.designator)}
    inner = _inner_bounds(board, constraints)
    nets = _signal_nets(board, constraints)
    comp_nets: dict[str, list[tuple[str, float]]] = {c.designator: [] for c in comps}
    for net, members in nets.items():
        weight = 1.0 / max(1, len(members) - 1)
        for des in members:
            if des in comp_nets:
                comp_nets[des].append((net, weight))

    pos: dict[str, list[float]] = {c.designator: [c.x, c.y] for c in comps}
    origin = {c.designator: (c.x, c.y) for c in comps}

    for _ in range(iterations):
        # 1) 网络引力
        new_pos: dict[str, list[float]] = {}
        for des, comp in by_des.items():
            if des in locked:
                new_pos[des] = list(pos[des])
                continue
            fx = fy = 0.0
            for net, weight in comp_nets[des]:
                members = nets[net]
                for other in members:
                    if other == des or other not in pos:
                        continue
                    fx += (pos[other][0] - pos[des][0]) * weight
                    fy += (pos[other][1] - pos[des][1]) * weight
            # 轻微回拉，避免器件被拉得太远
            fx += (origin[des][0] - pos[des][0]) * pull_origin
            fy += (origin[des][1] - pos[des][1]) * pull_origin
            dx = max(-max_step, min(max_step, fx * attraction))
            dy = max(-max_step, min(max_step, fy * attraction))
            nx, ny = _clamp_to_board(board, comp, pos[des][0] + dx, pos[des][1] + dy, inner)
            new_pos[des] = [nx, ny]
        pos = new_pos

        # 2) 软间距斥力：避免同层器件挤在一起导致飞线交叉增多
        if min_spacing > 0:
            for i in range(len(comps)):
                a = comps[i]
                da = a.designator
                for j in range(i + 1, len(comps)):
                    b = comps[j]
                    db = b.designator
                    if a.layer != b.layer:
                        continue
                    dx = pos[db][0] - pos[da][0]
                    dy = pos[db][1] - pos[da][1]
                    dist = math.hypot(dx, dy)
                    if dist < 1e-6:
                        dx, dy, dist = 1.0, 0.0, 1.0
                    if dist >= min_spacing:
                        continue
                    push = (min_spacing - dist) * spacing_strength
                    ux, uy = dx / dist, dy / dist
                    a_locked = da in locked
                    b_locked = db in locked
                    if a_locked and b_locked:
                        continue
                    if a_locked:
                        pos[db][0] += ux * push
                        pos[db][1] += uy * push
                    elif b_locked:
                        pos[da][0] -= ux * push
                        pos[da][1] -= uy * push
                    else:
                        pos[da][0] -= ux * push * 0.5
                        pos[da][1] -= uy * push * 0.5
                        pos[db][0] += ux * push * 0.5
                        pos[db][1] += uy * push * 0.5
                    for d, c in ((da, a), (db, b)):
                        if d in locked:
                            continue
                        nx, ny = _clamp_to_board(board, c, pos[d][0], pos[d][1], inner)
                        pos[d][0], pos[d][1] = nx, ny

        # 3) 重叠斥力（按包围盒重叠较小轴推开）
        for i in range(len(comps)):
            a = comps[i]
            da = a.designator
            for j in range(i + 1, len(comps)):
                b = comps[j]
                db = b.designator
                if a.layer != b.layer:
                    continue
                ba = transformed_bbox(a, pos[da][0], pos[da][1], a.rotation)
                bb = transformed_bbox(b, pos[db][0], pos[db][1], b.rotation)
                ox = min(ba[2], bb[2]) - max(ba[0], bb[0])
                oy = min(ba[3], bb[3]) - max(ba[1], bb[1])
                if ox <= 0 or oy <= 0:
                    continue
                if ox < oy:
                    push_x, push_y = ox * repulsion, 0.0
                    if pos[da][0] <= pos[db][0]:
                        push_x = -push_x
                else:
                    push_x, push_y = 0.0, oy * repulsion
                    if pos[da][1] <= pos[db][1]:
                        push_y = -push_y
                a_locked = da in locked
                b_locked = db in locked
                if a_locked and b_locked:
                    continue
                if a_locked:
                    pos[db][0] += push_x
                    pos[db][1] += push_y
                elif b_locked:
                    pos[da][0] -= push_x
                    pos[da][1] -= push_y
                else:
                    pos[da][0] -= push_x * 0.5
                    pos[da][1] -= push_y * 0.5
                    pos[db][0] += push_x * 0.5
                    pos[db][1] += push_y * 0.5
                # 夹回板内
                for d, c in ((da, a), (db, b)):
                    if d in locked:
                        continue
                    nx, ny = _clamp_to_board(board, c, pos[d][0], pos[d][1], inner)
                    pos[d][0], pos[d][1] = nx, ny

    # 3) 合法化：单独做重叠分离，不再施加网络引力
    _separate_overlaps(comps, pos, locked, board, inner)

    moves: list[Move] = []
    for comp in comps:
        des = comp.designator
        if des in locked:
            continue
        nx, ny = pos[des]
        if abs(nx - comp.x) > 0.05 or abs(ny - comp.y) > 0.05:
            moves.append(Move(des, round(nx, 4), round(ny, 4)))
    return Proposal(
        board_uuid=board.uuid,
        algorithm="force_directed",
        moves=moves,
        meta={
            "iterations": iterations,
            "attraction": attraction,
            "max_step_mm": max_step,
            "repulsion": repulsion,
            "signal_nets": len(nets),
        },
    )


def run_algorithm(
    spec: str,
    board: PcbBoard,
    constraints: LayoutConstraints,
    dataset: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    timeout: float = 120.0,
) -> Proposal:
    """运行内置算法名或外部 Python 脚本路径。"""
    if spec in _REGISTRY:
        return _REGISTRY[spec](board, constraints, dataset, params or {})
    if not os.path.isfile(spec):
        raise ValueError(
            f"未知算法：{spec}；可用内置算法：{', '.join(list_algorithms())}，或传入外部脚本路径"
        )
    if dataset is None:
        raise ValueError("运行外部算法需要提供数据集（dataset）")
    with tempfile.TemporaryDirectory(prefix="jlc_layout_") as tmp:
        input_path = os.path.join(tmp, "project_data.json")
        output_path = os.path.join(tmp, "proposal.json")
        with open(input_path, "w", encoding="utf-8") as f:
            json.dump(dataset, f, ensure_ascii=False)
        cmd = [sys.executable, spec, "--input", input_path, "--output", output_path]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            raise RuntimeError(
                f"外部算法运行失败（退出码 {proc.returncode}）：\n{proc.stderr[-1500:] or proc.stdout[-1500:]}"
            )
        if not os.path.isfile(output_path):
            raise RuntimeError("外部算法未生成提案文件 output.json")
        with open(output_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        prop = Proposal.from_dict(data)
        if not prop.algorithm:
            prop.algorithm = os.path.basename(spec)
        if not prop.board_uuid:
            prop.board_uuid = board.uuid
        return prop
