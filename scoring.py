# -*- coding: utf-8 -*-
"""PCB 布局打分系统。

把 metrics.py 的原始指标与 proposal.py 的校验结果归一化为 0-100 分，
输出总分、等级、各维度分数与问题统计。后续可接入模拟走线结果
（route_summary）以及 DeepPCB / PCBWorld / EEBench 等基准格式适配器。
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
from typing import Any

from constraints import LayoutConstraints
from metrics import compute_metrics
from middleware import board_from_dict, load_dataset
from proposal import Proposal, validate_proposal

DEFAULT_SCORE_WEIGHTS: dict[str, float] = {
    "legality": 0.25,
    "routability": 0.20,
    "wirelength": 0.20,
    "crossing_via": 0.15,
    "constraints": 0.10,
    "manufacturability": 0.10,
}

_GEOMETRY_ISSUES = {"overlap", "out_of_bounds", "keepout", "locked_moved", "unknown_designator"}
_CONSTRAINT_ISSUES = {"area", "relative"}


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def normalize_score_weights(weights: dict[str, Any] | None = None) -> dict[str, float]:
    merged = dict(DEFAULT_SCORE_WEIGHTS)
    if not weights:
        return merged
    for key, value in weights.items():
        if key in merged:
            try:
                merged[key] = max(0.0, float(value))
            except (TypeError, ValueError):
                pass
    if sum(merged.values()) <= 0:
        return dict(DEFAULT_SCORE_WEIGHTS)
    return merged


def _grade(total: float) -> str:
    for threshold, grade in (
        (90, "A+"), (85, "A"), (80, "A-"), (75, "B+"),
        (70, "B"), (65, "B-"), (60, "C+"), (50, "C"),
    ):
        if total >= threshold:
            return grade
    return "D"


def score_layout(
    board,
    proposal: Proposal | dict | None = None,
    constraints: LayoutConstraints | None = None,
    metrics: dict[str, Any] | None = None,
    validation=None,
    weights: dict[str, Any] | None = None,
    route_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """计算布局总分（0-100）、等级与各维度分数。

    route_summary 可来自模拟走线模块，例如：
    {"completion_rate": 0.95, "congestion": 0.25, "via_count": 12}
    """
    constraints = constraints or LayoutConstraints()
    prop = Proposal.from_dict(proposal) if proposal is not None else Proposal()
    validation = validation or validate_proposal(board, prop, constraints)
    metrics = metrics or compute_metrics(board, prop, constraints, validation=validation)
    weights = normalize_score_weights(weights)

    issue_counts = Counter(str(item.get("type") or "unknown") for item in validation.issues)
    geometry_issues = sum(count for typ, count in issue_counts.items() if typ in _GEOMETRY_ISSUES)
    constraint_issues = sum(count for typ, count in issue_counts.items() if typ in _CONSTRAINT_ISSUES)
    other_issues = sum(issue_counts.values()) - geometry_issues - constraint_issues

    # 1) 合法性：几何冲突、锁定件移动、越界等硬性问题
    legality = 100.0 if geometry_issues == 0 else max(0.0, 100.0 - 25.0 * geometry_issues)

    # 2) 约束满足度：左右/上下/区域/相对位置
    constraint_score = (
        100.0 if constraint_issues == 0 else max(0.0, 100.0 - 30.0 * constraint_issues)
    )

    # 3) 可布线性：优先使用模拟走线完成率，否则用飞线交叉/重叠代理
    signal_nets = max(1, int(metrics.get("signal_net_count", 0) or 0))
    crossing = float(metrics.get("crossings_signal", 0) or 0)
    crossing_per_net = crossing / signal_nets
    if route_summary:
        completion = float(route_summary.get("completion_rate", 1.0) or 0.0)
        congestion = float(route_summary.get("congestion", 0.0) or 0.0)
        routability = _clamp(100.0 * completion - 20.0 * congestion)
    else:
        routability = _clamp(
            100.0 - 12.0 * crossing_per_net - 20.0 * int(metrics.get("overlap_pairs", 0) or 0)
            - 5.0 * geometry_issues
        )

    # 4) 线长：按每个信号网络的平均 HPWL / MST 归一化
    hpwl_avg = float(metrics.get("hpwl_signal_mm", 0) or 0) / signal_nets
    mst_avg = float(metrics.get("wirelength_signal_mm", 0) or 0) / signal_nets
    wirelength = _clamp(
        100.0 - max(0.0, hpwl_avg - 5.0) * 3.0 - max(0.0, mst_avg - 5.0) * 2.0
    )

    # 5) 交叉与过孔：交叉密度 + 模拟走线过孔密度（若有）
    via_penalty = 0.0
    if route_summary and route_summary.get("via_count") is not None:
        via_per_net = float(route_summary.get("via_count", 0) or 0) / signal_nets
        via_penalty = 5.0 * via_per_net
    crossing_via = _clamp(100.0 - 25.0 * crossing_per_net - via_penalty)

    # 6) 可制造性：重叠、越界、keepout 与其他冲突的惩罚
    manufacturability = _clamp(
        100.0
        - 25.0 * int(metrics.get("overlap_pairs", 0) or 0)
        - 10.0 * (issue_counts.get("out_of_bounds", 0) + issue_counts.get("keepout", 0))
        - 3.0 * other_issues
    )

    subscores = {
        "legality": round(legality, 2),
        "routability": round(routability, 2),
        "wirelength": round(wirelength, 2),
        "crossing_via": round(crossing_via, 2),
        "constraints": round(constraint_score, 2),
        "manufacturability": round(manufacturability, 2),
    }
    weight_sum = sum(weights.values())
    total = sum(subscores[k] * weights[k] for k in subscores) / weight_sum
    hard_pass = bool(validation.ok)
    if not hard_pass:
        total = min(total, 60.0)
    total = round(_clamp(total), 2)
    return {
        "total_score": total,
        "grade": _grade(total),
        "hard_pass": hard_pass,
        "subscores": subscores,
        "weights": weights,
        "issue_counts": dict(issue_counts),
        "raw_metrics": metrics,
        "route_summary": dict(route_summary or {}),
        "notes": [
            "合法性/约束/可制造性来自提案校验器与指标代理",
            "可布线性当前使用飞线交叉代理，接入模拟走线后改用 completion_rate",
        ],
    }


def format_score(score: dict[str, Any]) -> str:
    lines = [
        f"总分：{score['total_score']:.2f}  等级：{score['grade']}  "
        f"硬性校验：{'通过' if score['hard_pass'] else '未通过'}",
        "各维度：",
    ]
    for key, value in score["subscores"].items():
        weight = score["weights"].get(key, 0)
        lines.append(f"  {key:<16} {value:>6.2f}  (权重 {weight:g})")
    if score.get("issue_counts"):
        lines.append(f"问题统计：{score['issue_counts']}")
    rs = score.get("route_summary") or {}
    if rs:
        lines.append(
            f"模拟走线：完成 {rs.get('completion_rate', 0) * 100:.0f}% · "
            f"总长 {rs.get('total_length_mm', 0):.1f} mm · 过孔 {rs.get('via_count', 0)} · "
            f"拥塞 {rs.get('congestion', 0):.2f}"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="PCB 布局打分")
    parser.add_argument("--input", required=True, help="中间件数据包 project_data.json")
    parser.add_argument("--proposal", default=None, help="布局提案 proposal.json（不传则给原始布局打分）")
    parser.add_argument("--weights", default="{}", help="各维度权重 JSON")
    parser.add_argument("--simulate-routing", action="store_true", help="使用快速模拟走线结果计算可布线性")
    parser.add_argument("--out", default=None, help="评分结果输出 JSON")
    args = parser.parse_args()

    dataset = load_dataset(args.input)
    board = board_from_dict(dataset.get("pcb") or {})
    constraints = LayoutConstraints.from_dict(dataset.get("constraints"))
    proposal = None
    if args.proposal:
        with open(args.proposal, "r", encoding="utf-8") as f:
            proposal = Proposal.from_dict(json.load(f))
    weights = json.loads(args.weights or "{}")
    route_summary = None
    if args.simulate_routing:
        from routing_preview import simulate_routing

        route_summary = simulate_routing(board, proposal, constraints).summary()
    score = score_layout(
        board, proposal, constraints, weights=weights, route_summary=route_summary
    )
    print(format_score(score))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(score, f, ensure_ascii=False, indent=2)
        print(f"已保存评分：{args.out}")


if __name__ == "__main__":
    main()
